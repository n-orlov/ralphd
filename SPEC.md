# ralphd — product spec

An autonomous coding loop you can run on a laptop. One Docker container per job,
an AI coding agent looped over a PRD until the work is verifiably complete, and a
CLI plus local web hub to start, watch, steer and post-mortem it.

Interaction model: **`ralphctl` is the product surface.** Every operator action
is a CLI command, and every one of them is documented to be driven by a human or
by another agent. The web hub is a read-mostly window onto the same state; it
adds no capability the CLI lacks.

**How this document works.** It describes the product as it is meant to be, in
the present tense: one design, with the reasons that constrain it. It does
**not** narrate its own revisions — no "changed from", no "previously", no task
or issue numbers as provenance, no phase numbers. Three other places carry that
record and are the only ones that should: `git log` for how the design changed
and why, `docs/roadmap.md` for what gets built when, and `docs/prds/` for the
briefs individual waves of work were built from. **A sentence that only makes
sense if you already know what the spec used to say, or which version is in
flight, is a defect here** — it rots on its own schedule, and it teaches the
reader to trust the least reliable copy of the history. Reasons are not history:
"the first retry waits 2 seconds because most gateway blips clear inside one
attempt" is a constraint and belongs; "the backoff was made more aggressive"
does not.

Scope note: this file is the snapshot. `docs/architecture.md`, `docs/cli.md`,
`docs/api.md` and `docs/llm-profiles.md` remain the long-form references and go
deeper than this document does on their own subjects; where one of them
disagrees with the code, the code wins and the doc is wrong.

1. [Why](#1-why)
2. [Stack](#2-stack)
3. [Architecture](#3-architecture)
4. [The loop](#4-the-loop)
5. [Data model](#5-data-model)
6. [Job configuration](#6-job-configuration)
7. [LLM profiles](#7-llm-profiles)
8. [Fault model and resilience](#8-fault-model-and-resilience)
9. [HTTP API](#9-http-api)
10. [ralphctl](#10-ralphctl)
11. [Hub UI](#11-hub-ui)
12. [Artifacts and notifications](#12-artifacts-and-notifications)
13. [Security](#13-security)
14. [Testing](#14-testing)
15. [Deferred](#15-deferred)
16. [Open questions](#16-open-questions)

---
## 1. Why

ralphd runs the **Ralph technique** — an autonomous coding agent looped over a PRD
until the work is verifiably done — as a managed job instead of a shell session. A
**job** is one PRD executed to a verdict. It gets its own Docker container, its own
run directory on the host, an HTTP API for observation and mid-flight steering, and a
terminal state that is recorded whether or not anybody was watching when it happened.
Two executables carry the whole product: `ralphctl` on the host (start, observe,
steer, collect, resume, repair) and `ralphd-engine` inside the container (the loop
supervisor plus the API, PID 1, one process).

The loop itself is small: planning writes a task list, a worker executes one task per
iteration, an independent review re-checks every PRD requirement, and only the
reviewer's `VERIFIED` ends the job successfully (§4). Every iteration is a fresh agent
process (`pi`, or the wrapper of the `claude-code` or `codex` harness its hat names); continuity flows through files in the run directory, never through a live
process's memory. That is what makes an iteration interruptible, a job resumable, and
a container disposable.

The reason this is a daemon and a CLI rather than a shell loop is that the jobs are
long. A run that spends 22 hours and 100M tokens on a PRD cannot depend on a laptop
lid staying open, on a terminal session staying attached, on a `tmux` server
surviving a reboot, or on the operator being present at the moment something goes
wrong. Nor can it depend on the network: the agent talks to an LLM endpoint over the
whole of those 22 hours, and that endpoint will not be up for all of them. Run the
loop by hand and every one of those events costs the work done so far, because the
only place the loop's state existed was the process you just lost.

So the design is shaped by a handful of properties of this problem domain, all of
them mundane and all of them expensive:

- **A transient endpoint fault is indistinguishable, at the call site, from the
  agent failing.** Both are a subprocess that ends badly. A loop that scores them the
  same lets four minutes of DNS trouble eat iterations, approaches and a task's
  validation attempts — the budget meant for *thinking* is spent on failures that
  never reached a model. Worse, the failure shape that actually happens is an in-band
  provider error at **exit code 0** with zero tokens billed, which a naive
  "did it exit nonzero?" check reads as success.
- **The most valuable output of a failed job is the explanation, and it is produced
  last.** A post-mortem iteration that runs immediately after an endpoint outage
  fires into the same dead endpoint, gets nothing, and — if nobody checks its result
  — leaves a run with no record of why it ended. A hundred iterations of work then
  answer no questions at all.
- **The agent has hands.** With a docker socket mounted it can build images and run
  containers, which means it can also `docker rm -f` the container it is running
  inside. A cleanup idiom that selects containers by the run label alone selects the
  job container too, and the agent following that instruction kills its own run
  mid-iteration.
- **Everything the agent touches is transcribed.** Tool arguments and command output
  land verbatim in an iteration transcript that lives on the host forever. One
  `cat ~/.git-credentials` is a permanent credential leak in a file the operator
  will later paste into a bug report.
- **Money is only visible if it is measured honestly.** A gateway that bills tokens
  and reports no price turns into `$0.0000` the moment any code writes
  `cost or 0` — and a cost-optimising model strategy then has an all-zero signal to
  optimise against.

The operator is a human at a terminal or another AI agent driving the same commands;
the CLI is written for both, so every command takes `--json`, exit codes are
documented per command, and there is no hidden session state. The mental model is
deliberately close to a container runtime's: you start a job, you list jobs, you look
at one, you nudge it, you stop it, and if the machine dies you resume it. The
authoritative artifact is never the container — it is `~/.ralphd/runs/<run-id>/`,
which the container merely writes into. `ralphctl` reads that directory when the
container is alive *and* when it is long gone, so a dead run is still a readable run.

Nothing about a job assumes a cloud, a CI system, a secret manager, or a corporate
network. What it needs is a docker daemon, an LLM endpoint it can reach, and a
directory to write into. The credentials for anything else — git forges, Jenkins,
SonarQube — arrive as operator-prepared env files that the agent sources on demand.

### Hard requirements (the acceptance bar)

| # | Requirement | Consequence if broken |
|---|---|---|
| **R1** | **The environment must not be able to destroy a job.** A fault in the LLM endpoint, the network, or the gateway costs a job wall-clock time and nothing else: it is classified (`faults.classify_fault`), retried in place with escalating backoff against a wall-clock **outage budget**, refunded so it never counts against `iterations`, and it never advances an approach, the no-progress stagnation guard, or a task's `validationAttempts`. | Otherwise a four-minute DNS wobble spends ~40 iterations and 4 of 8 approaches, and the job dies with a timeout message that names nothing. Every phase must be covered (`INFRA_RETRY_PHASES` is all five), because an outage does not care which prompt is running. |
| **R2** | **Operator-initiated termination is never undone.** An `abort`/`stop` is recorded durably (`operator-termination.json` in the run dir) and is authoritative over every automatic mechanism: `classify_fault(operator_abort=...)` can never call it `"infra"`, the backoff wrapper never re-runs the iteration the operator just stopped, and `doctor --fix` never auto-resumes such a run. | Otherwise a `SIGINT` — which `pi` reports as the bare in-band error `aborted`, textually identical to a provider aborting a stream — reads as a transient fault, and the run the operator deliberately killed sits in backoff or comes back as a fresh container. |
| **R3** | **The run directory on the host is the source of truth and outlives the container.** `~/.ralphd/runs/<run-id>/` is *always* a bind-mount (at `/run/ralphd`); `status.json`/`tasks.json` are written temp-then-rename; every host-side surface — `status`, `logs`, `runs`, the hub, `repair` — falls back to reading that directory when the API is unreachable, and says so (`"live": false`) rather than erroring. | Otherwise the container's death takes the run's observability with it: 29,720 lines of on-disk transcript with an empty log tail in the UI, `tasks: (none)` next to a 25 KB `tasks.json`, and every post-mortem done by hand in `output.jsonl`. |
| **R4** | **Every terminal state produces a post-mortem or an explicit record of why it could not.** The optional `reflect` iteration runs exactly once, strictly after the terminal state, through the same retry wrapper; a failure is recorded as `status.json`'s `reflect: {ok: false, error: …}` plus `artifacts/reflection/FAILED.md` and surfaced by `ralphctl status` and the hub. A signal taking the engine down, a spend cap on `reflect` or `total` (§4.5) that refuses the reflection before it dispatches (`attempted: false`), or a live spend interrupt that stops it mid-attempt (`attempted: true`), instead records `reflect: {ok: null, attempted, skipped}` — no failure verdict, no tombstone (§8.4). A reflection attempt that failed on its own (a paid failure whose retry, or a malformed payload whose contract re-ask, a spent cap refused) is still an ordinary failure, `ok: false` plus `FAILED.md`. Whichever it is, a spent cap then also decides the run's ending. | Otherwise the analysis of the run silently produces nothing — the one outcome indistinguishable, from outside, from never having asked for it. |
| **R5** | **"Done" is a claim; only verification is a verdict.** The worker's whole-plan `"plan_complete"` verdict (retiring the `<promise>COMPLETE</promise>` marker, v0.14 requirement O) gates entry to review and nothing else; the job succeeds only on the reviewer's own `{"verdict": "verified"}` contract report, and only when no steering is left unconsumed. A budget exhausted before review ever renders a judgement now **holds** — the run enters the non-terminal `exhausted` state with `verdict: null` (v0.24 requirements A–D, #169; named `exhausted` since v0.36) rather than being granted an extra off-budget review or ending terminal `failed`/`unverified` with the work done and nobody having looked at it — and a plan whose only unresolved tasks are `failed` ones is routed to review by the engine rather than left to stagnate (§5.3). | Otherwise a confident agent ends the job, and the two shapes that actually cost operators time recur: a "successful" run nobody re-checked, and a `failed/unverified` run whose work was in fact complete but whose last budgeted iteration went to finishing it instead of reviewing it. |
| **R6** | **Secrets never reach disk or a transcript.** Credentials arrive as `<name>.env` files, are placed at `~/.creds/*.env` (mode `0600`) by the engine itself, and are never auto-exported into the agent's environment; only file *names* ever reach the run dir, the persisted job config, or a log line. On top of the prompt rule, redaction is **mechanical**: known secret values are scrubbed from `output.jsonl` at write time, from `events.jsonl` at emit time, and again as `GET /logs` serves. The redaction set is memory-only and no route returns it. | Otherwise one `cat` of a cred file, or one `docker inspect` of the engine container, writes a live token into host-visible history permanently — which prompt guidance alone demonstrably does not prevent. Persisting the redaction map to enable a second pass would put every secret on disk next to the transcript it protects, so that is forbidden too. |
| **R7** | **Unknown cost reads as unknown, never as `$0.0000`.** An iteration with tokens but no provider-quoted price is marked `costPriced: false`; a run total mixing priced and unpriced iterations reads *partial*; an optional host-side pricing map may supply a *derived* cost, which lives in its own `costDerivedUSD` field with its own marker and is never merged into provider-reported `costUSD`. | Otherwise a 102M-token run reads as free, a cheap per-hat models table optimises against zeros, and no surface can distinguish "free" from "unmeasured". |
| **R8** | **The engine cannot be killed by the agent it supervises.** The job container carries `ralphd.role=job` alongside `ralphd.run=<run-id>`, siblings carry `ralphd.role=sibling`, and the container is told its own name via `RALPHD_SELF_CONTAINER_ID`. Every documented cleanup command — prompt, skill example, docs — is the two-filter, sibling-only form. | Otherwise the idiom ralphd itself teaches deletes the job container mid-iteration: that iteration's work and transcript are lost and the run dir is left non-terminal, which is exactly how a run becomes a zombie that `status` reports as healthy and still-running. |
| **R9** | **A job is resumable from its own run directory.** A fresh `ralphd-engine` over an existing run dir seeds `iterations_used` from the highest *completed* iteration, resumes the recorded approach, skips planning, and treats a topped-up `iterations` as remaining budget. `resume` reproduces the original `docker run` wiring from files (`llm-wiring.json`, `env-wiring.json`, `host.json`), not from the resuming shell. Concurrency is bounded by an exclusive `flock` on `<run-dir>/.lock`; an on-disk `schemaVersion` newer than the build refuses to run. | Otherwise recovery re-plans from scratch, or — worse — resumes into a credential-less container and fails instantly on every iteration because the `-e` flags only ever existed in the shell that typed `start`. Two engines over one run dir would interleave writes into `status.json` and `events.jsonl`. |
| **R10** | **The CLI's `--json` output is a stable machine interface.** Every command supports it, the schema is stable, human text goes to stderr on that path, and exit codes are documented (`0` success · `1` error · `2` usage · `3` unknown run · `4` API unreachable · `5` invalid in current state · `130` follow interrupted). Followers reconcile against live state: a terminal-state event ends a stream only when it is the log's last event *and* the engine is not live. | Otherwise the documented agent completion-wait (`ralphctl watch <id> --json \| jq …`) returns a *historical* `aborted` from before a resume and exits `0` while the job is still running — failing silently, successfully, and precisely after a crash recovery, which is when supervision matters most. |
| **R11** | **Steering is never silently discarded.** A steering file is only marked consumed by a phase whose prompt tells the agent to act on it (`planning`, `worker`, `steer`); a `VERIFIED` verdict is refused while anything the exit gate names is outstanding — an **unsettled** steering file (deferred once through `steering_pending_at_verified`, so the ordinary dispatch loop routes it to the `steer` hat at absolute top priority) or a **non-terminal steering-origin task** (`settled` is not `done`, task 013/requirement I, #98); and every terminal `status.json` carries `unconsumedSteering`. | Otherwise a note accepted with `202` while the worker was in flight is recorded as consumed by a review iteration that was never going to act on it, or is stranded forever by a run that went terminal — and a terminal run never reads pending steering again. Gating on the *file* alone was not enough either: a message can be `consumed` with three quarters of the work it asked for undone. |
| **R12** | **Zero environment coupling.** A job needs a docker daemon, a reachable LLM endpoint, and a writable directory. No cloud service, no CI, no secret manager, no corporate network; the container has no docker socket and no host network unless explicitly opted in. | Otherwise the thing cannot be run on a laptop, which is the only deployment target it has. |

A misconfiguration must still fail fast — R1 and that requirement pull against each
other, and the tension is resolved explicitly rather than by tuning: a broken
credential fails identically in 0.6 s every time, an outage varies and takes time, so
shape-over-time (not error text) decides which one is in front of the loop (§8.4).

### Non-goals (out — do not add)

Multi-job orchestration, queueing, or parallel-job scheduling — **the `--json` CLI is
deliberately sufficient for an external orchestrator**, human, script, or agent · a
daemon or supervisor process of any kind (self-recovery rides on `ralphctl doctor
--fix` invoked from the operator's own cron/systemd) · remote/daemon mode as a
*product* — the `--api-token` + `--api-bind` options already make it possible; TLS,
discovery and making it *nice* are out · agent runtimes beyond the `pi`, `claude-code`
and `codex` harnesses (no opencode backend) · provider or model failover on
outage (retrying the same endpoint is this version's answer; failover needs a policy
design of its own) · an npm/node build step for the hub (the bundle is static files
served by the CLI) · a separate hub server process to manage · a cloud service, a
hosted control plane, or any multi-tenant story · product releases: published
ralphd images or PyPI releases (nothing in this repo releases ralphd; its CI, `docs/ci.md`,
tests the tree, and its images job pushes only CI's own test images to the site's
registry) · a `"degraded"` value
in `state` (that case is `health` + `infraWait`, so terminal-state consumers keep
working) · PID-namespace isolation of an *iteration* (v0.7 made the engine
unsignalable from inside the container by uid instead, §13.4; what a namespace
would add beyond that is telling "stop this iteration" from "the container is
being torn down") · inbound remote control beyond the documented API · web-scale
anything.

The boundary is **one job, one container, one PRD, one verdict**. Anything that would
make ralphd reason about *several jobs at once* — priorities, queues, fair-share of an
endpoint — belongs to whatever drives `ralphctl`, which is why the machine-readable
surface exists. Anything that would make it reason about *several machines* is deferred
rather than rejected, but no part of the current design may assume it arrives.

---

## 2. Stack

- **Python ≥ 3.11** (`requires-python`), one distribution named `ralphd`, two console
  scripts: `ralphctl` → `ralphd.cli.main:main`, `ralphd-engine` →
  `ralphd.engine.main:main`. Built with `hatchling` from `src/ralphd`.
- **Engine runtime dependencies, all three of them:** `fastapi>=0.110`,
  `uvicorn>=0.29`, `pyyaml>=6.0`. Nothing else is imported at runtime.
- **The CLI is stdlib-only** — `argparse` + `urllib.request`, no HTTP client library,
  no TUI framework — so `pipx install` stays light and the host side has no
  dependency on the engine's web stack. `ralphctl ui` follows the same rule: the hub
  is `http.server`/`ThreadingHTTPServer`, deliberately not `fastapi`/`uvicorn`.
- **The hub bundle is static.** `src/ralphd/cli/web/{index.html,app.js,style.css}`,
  plain HTML/JS/CSS, packaged into the wheel and served by the CLI. **No npm, no
  node, no build step, no bundler** — the price is no framework, and the return is
  that a `pipx`-installed `ralphctl` can serve the UI with nothing else present.
- **Docker is driven through the `docker` CLI as a subprocess**, never a Python SDK:
  one module-level constant, `DOCKER = os.environ.get("RALPHD_DOCKER", "docker")`, is
  the whole integration. That buys `RALPHD_DOCKER=podman` for free, makes every
  container operation reproducible by hand from the recorded argv, and lets the test
  suite substitute a stub `docker` on `PATH` with no in-product test hooks.
- **Agent runtime: `pi`** (`@earendil-works/pi-coding-agent`), the default of the three
  harnesses in `config.HARNESSES` (`pi`, `claude-code`, `codex`), spawned once per
  iteration as a subprocess emitting NDJSON events on stdout; a hat on `claude-code` or
  `codex` runs that harness's wrapper instead, and its iteration is recorded in the same
  pi-shaped `output.jsonl`. Both it and Node are
  **pinned** in the image (`PI_VERSION=1.10.0`, Node 22 via NodeSource; the `codex` harness's CLI `@openai/codex` is pinned the same way, `CODEX_VERSION=0.171.0`, installed by the same npm step, and the derived-image recipe copies that pin) because npm
  silently resolves an ancient `pi` when the node engine requirement is unmet — pin
  both and the failure is loud instead of subtle. Single NDJSON lines routinely
  exceed asyncio's 64 KiB default, so the reader is opened with
  `STREAM_LIMIT = 16 MiB`.
- **Image base:** `python:3.12-slim-bookworm`, plus `git`, `curl`, `ca-certificates`,
  `jq`, `ripgrep`, `procps`; a non-root `agent` user at uid 1000 that *iterations*
  run as (the image deliberately sets no `USER`: the engine starts as root and
  drops its effective uid to `agent` so an iteration cannot signal it, §13.4); the static docker
  **client** (`DOCKER_VERSION=29.7.2`, inert without a socket); and
  `@playwright/cli` (`PLAYWRIGHT_CLI_VERSION=0.1.14`) with headless Google Chrome —
  the `chrome` channel specifically, because that is playwright-cli's default and
  chromium would add ~500 MB for no default-path gain. `PI_OFFLINE=1`.
- **Tests:** `pytest>=8` with `pytest-asyncio` in `asyncio_mode = "auto"`. A test's layer is
  its directory (`tests/unit/`, `tests/component/<area>/`, `tests/e2e/`); `pyproject.toml`
  declares the lane markers `docker` (real docker-sibling e2e, skips cleanly with no socket),
  `browser` (real playwright-cli e2e for the hub, skips cleanly when absent) and `nightly` (an
  individual inherently slow node). Below e2e, behaviour is driven with a fake clock, a scripted
  agent and a fake docker client; e2e drives the real `ralphctl` and a real `ralphd-engine`
  process. The harness is the stub binaries put on `PATH` (`tests/stub-pi/pi`,
  `tests/stub-docker/docker`, `tests/docker-hostpath-wrapper/docker`) plus a `conftest.py`
  "live test engine" fixture that launches `ralphd-engine` directly against a temporary registry
  so `ralphctl` talks to it as if a container had started normally. Lint is `ruff`
  (`line-length = 100`, `target-version = "py311"`). CI is Jenkins (`docs/ci.md`).

---

## 3. Architecture

```
 host                                        │ job container (one per job)
                                             │
 ralphctl start/resume ──── docker CLI ───────► ralphd-engine  (PID 1, one process)
 ralphctl status/logs/steer/retry/abort       │   ├─ LoopSupervisor  (asyncio task)
        │                                    │   │    plan → work → review
        │   HTTP  :<ephemeral> → :7777        │   │    spawns one `pi` per iteration
        └────────────────────────────────────────►  └─ uvicorn/FastAPI  :7777
                                             │        status·tasks·iterations·events
 ralphctl ui  (http.server + static bundle)   │        logs·steering·retry·abort·config
        │ proxies live APIs, falls back to disk
        ▼                                    │
 ~/.ralphd/runs/<id>/    ─── bind-mount ──────►  /run/ralphd     (engine-owned)
 ~/.ralphd/configs/<id>/ ─── bind-mount ro ───►  /config         (job input)
 <workspace host dir>    ─── bind-mount ──────►  /workspace[/<name>]  (agent-owned)
                                             │  ~/.creds/*.env  (0600, placed by engine)
 docker daemon ◄── optional --allow-docker ───┤  ~/.ralphd/config-overlay/ (writable)
        └─ sibling containers (ralphd.role=sibling)
```

Three properties fall out of that picture. **The container is disposable and the run
dir is not** — every durable fact about a job is a file under `/run/ralphd`, which is a
host directory. **The engine is one process**, so "interrupt this iteration" is a plain
`SIGINT` to the `pi` child's process group and needs no IPC. And **the host side is
stateless** apart from `~/.ralphd/`, so any number of invocations from any number of
terminals see the same truth.

### 3.1 Processes and where they run

| process | where | lifetime | role |
|---|---|---|---|
| `ralphctl <cmd>` | host | one command | prepares the config dir, invokes `docker run`, talks HTTP to a run's API, reads the run dir. Stateless except `~/.ralphd/`. |
| `ralphd-engine` | container, PID 1 | the job | `amain()`: takes the run-dir lock, checks `schemaVersion`, places creds and skills, builds the redaction set, copies the PRD if needed, then runs `LoopSupervisor.run_job()` and `uvicorn` as two asyncio tasks in one event loop. |
| `pi` | container, child of the engine | one iteration | the coding agent. Fresh process per iteration; NDJSON on stdout is scrubbed and appended to `iterations/NNNN/output.jsonl`. Killed by process group on every exit path — never orphaned. |
| `ralphctl ui` | host, foreground | until Ctrl-C | the hub: `/api/...` JSON over the registry, proxying each run's live API and degrading to the run dir; the static bundle on every other path, with unmatched paths falling back to `index.html`. |
| sibling containers | host docker daemon | as the job decides | toolchains the thin image lacks (§3.4). Siblings of the job container, not children — the daemon knows no parentage between them. |

`ralphd-engine` is configured entirely by `RALPHD_*` environment variables and the
mounted `/config`; it takes no positional arguments. `--help`/`--version` are parsed
by `argparse` in `build_arg_parser()` and exit before `amain()` runs — no config load,
no directory creation, no port bound, no lock taken — so they are safe to run bare
against a host with live jobs. Exit codes are disjoint and documented: `0` job
succeeded, `1` job did not succeed, `2` no PRD at `/run/ralphd/prd.md` or
`/config/prd.md`, `3` `EXIT_RUN_DIR_LOCKED` (another live engine holds
`<run-dir>/.lock`), `4` `EXIT_SCHEMA_TOO_NEW`. `SIGTERM`/`SIGINT` to the engine abort
the job and let the process wind down through the normal terminal path rather than
dying mid-write. Task 009 (PRD v0.11 requirement D) adds one more: `5`
`EXIT_UNROUTABLE_HAT_MODEL` — a configured hat's model ref names a provider
the profile's own `~/.pi/agent/models.json` does not declare, checked before
iteration 1 (`engine/llm.py:check_hat_routes`), never via a live gateway call. The check is per harness: a `pi` rung's provider key must be in `models.json`'s `providers` or in the profile's `builtin_providers` (read from `llm-wiring.json`'s `builtinProviders`; with neither, the `pi` rungs are not checked), and a `claude-code` rung's ref must have the provider key `anthropic` whatever `models.json` holds (unless the ref is a key of the profile's `anthropic_compatible` `models`, persisted in `llm-wiring.json` as `anthropicCompatible` and loaded into `JobConfig.anthropic_compatible` (E.6); such a rung needs the block's endpoint and token variables set, `check_declared_settings`) (a hat with no ref lets the Claude Code CLI pick its default), and a `codex` rung's ref must be an OpenAI-family route whatever `models.json` holds (`config._model_family`: the ref's provider declares `wire: openai-responses` in the profile's provider block, persisted in `llm-wiring.json` as `providers` and loaded into `JobConfig.provider_decls`, else the ref contains `openai`); a `codex` hat on any other ref is refused with the message "the codex harness only serves OpenAI-family models". A `codex` rung whose provider declares `base_url_env` or `token_env` is also refused when that variable is not set in the engine's environment (`check_declared_settings`, E.3), so a hat the codex wrapper would refuse (`codex_gateway_not_configured`) is never dispatched. The error names the hat, the tier where there is one, the ref and, for `claude-code` and `codex`, the harness.

The API is FastAPI on `:7777` in the same process as the loop. It reads state files
and writes only to the steering inbox, the config overlay, and the supervisor's
control channel: `GET` for `/healthz`, `/version`, `/status`, `/tasks`, `/prd`,
`/notes`, `/iterations[/{n}[/output]]`, `/logs`, `/events` (SSE), `/artifacts`,
`/config`; `POST` for `/steering`, `/interrupt`, `/tasks/{task_id}/undefer`, `/pause`, `/resume`, `/retry`,
`/abort`, `/shutdown`; `PATCH /config/budget`; and `GET`/`PUT`/`DELETE` under
`/config/{prompts,skills,creds,llm}`. Default posture is loopback-only with **no
auth**; `--api-token` makes `Authorization: Bearer` mandatory on every route (§9.1, §13.3).

### 3.2 The container model

`ralphctl start` assembles one `docker run` invocation and records enough to
reproduce it:

```
docker run -d --name ralphd-<run-id> --init \
  -p 127.0.0.1:<port>:7777 \
  --label ralphd.run=<run-id> --label ralphd.role=job \
  -v <registry>/runs/<run-id>:/run/ralphd \
  -v <registry>/configs/<run-id>:/config:ro \
  -v <host workspace>:/workspace \
  -e RALPHD_SELF_CONTAINER_ID=ralphd-<run-id> [... env wiring ...] \
  <image>
```

- **The container name is chosen by the CLI**, in one place
  (`job_container_name()` → `ralphd-<run-id>`), and doubles as
  `RALPHD_SELF_CONTAINER_ID`: docker accepts a name anywhere it accepts an id, and
  unlike the 64-hex id the name is known *before* `docker run` returns, so the agent
  can be told which container never to touch.
- **`/run/ralphd` is always a bind-mount** of `<registry>/runs/<run-id>/`, and is
  engine-owned. **`/config` is mounted read-only**: operator-provided config is
  immutable job input. **`/workspace`** is agent-owned — a single bare
  `--workspace <dir>` mounts there directly; two or more each require a `:name` and
  mount at `/workspace/<name>` side by side, with `RALPHD_WORKSPACES=<names>` telling
  the prompts what is where so the agent never has to guess from a listing. With no
  `--workspace` at all the engine creates `/workspace` inside the run dir and
  planning clones the PRD's repositories itself.
- **Credentials are placed by the engine, not the entrypoint** —
  `creds.place_creds()` copies `/config/creds/*.env` and `*.vars` to `~/.creds/` at mode
  `0600`, keeping secret handling inside the same process that guarantees values never
  reach `/run/ralphd`, `events.jsonl`, stdout or the persisted `job.yaml`. Values
  are *not* exported into the engine's or the agent's environment: a credential is
  visible only to a command that sources its file.
- **Runtime config mutations land in a container-local writable overlay**,
  `$HOME/.ralphd/config-overlay/` (`RALPHD_CONFIG_OVERLAY_DIR`) — neither `/config`
  (read-only, and host-visible input should not be mutated by the running job) nor the
  run dir (host-visible history, and where creds must never appear). Resolution order
  for every config-relative read, implemented once in `engine/config.py`: overlay →
  `/config` → builtin default. The overlay dies with the container, by design.
- **Networking.** Default is the bridge network with `-p <api-bind>:<port>:7777`, so
  docker's publish rule is a second isolation layer independent of what the engine
  binds internally. `--network host` removes that layer — port publishing is
  meaningless in the host namespace — so instead the engine is told
  `RALPHD_PORT`/`RALPHD_BIND` and binds the host port itself. There, `--api-bind` is
  the *only* boundary between the job's API and the network; `doctor` flags the
  caveat rather than making the operator reconstruct it.
- **Labels.** Both labels are always applied, with or without `--allow-docker`:
  `ralphd.run=<run-id>` identifies the run, and `ralphd.role=job` distinguishes *this*
  container from the siblings a job may start (§3.4).
- **Environment wiring** injected by the CLI: `RALPHD_RUN_DIR`, `RALPHD_CONFIG_DIR`,
  `RALPHD_WORKSPACE_DIR` (baked into the image), `RALPHD_WORKSPACES`,
  `RALPHD_SELF_CONTAINER_ID`, `RALPHD_API_TOKEN`, `RALPHD_PORT`/`RALPHD_BIND` for
  host-network jobs, `RALPHD_RUN_ID` + `RALPHD_HOST_RUN_DIR` +
  `RALPHD_HOST_WORKSPACE`/`RALPHD_HOST_WORKSPACES` for docker-socket jobs, plus
  whatever the LLM profile and `--forward-env`/`--llm-env`/`--env` resolved to.
- **The agent uid runs every iteration.** Both harnesses spawn their iteration
  through the same path as the agent uid (`privsep.agent_child_kwargs()`, §13.4).
  On the `claude-code` harness that child is the wrapper,
  `python -m ralphd.harness.claude_code`, and the Claude Code CLI it starts
  inherits the same uid. `ClaudeCodeRunner` never runs the wrapper as root: when
  the child's uid would be 0 it spawns nothing and records the in-band error
  `claude_code_runs_as_root`.
- **Completion.** `on_complete: exit` (the default) exits the container `0` on
  success and `1` otherwise, leaving state in the run dir either way;
  `on_complete: idle` keeps the engine and its API up with the agent never spawned
  again — an explicit debugging opt-in the operator ends with `ralphctl stop`.
- **Self-protection.** The engine takes an exclusive non-blocking `flock` on
  `<run-dir>/.lock` at startup and exits `3` if another live engine holds it, without
  touching any other file. Because a `flock` is kernel-held and process-lifetime, a
  `SIGKILL`ed engine leaves no stale lock and a fresh one can start immediately.

#### The job image

Until v0.6 `container/Dockerfile` existed and nothing built it: `--image` only
ever *selected* a tag somebody had built by hand, so a run could quietly execute
a ten-day-old engine against today's source. The image is now **a function of
its inputs**, resolved and built by `ralphctl start` itself. Three tag
namespaces, because the three hashes are not comparable and a staleness check
must not confuse them:

| reference | means | hash covers |
|---|---|---|
| `ralphd:<hash>` | the default job image, built from this checkout | `container/`, `pyproject.toml`, `src/ralphd/` (`cli/image.py: IMAGE_INPUTS`) |
| `ralphd-base:<hash>` | an operator's own Dockerfile, built as a **base** | that Dockerfile's name plus its whole build context |
| `ralphd-derived:<hash>` | the engine and `pi` layered onto a base | the base reference, the image inputs and the generated recipe |

- **A supplied image or Dockerfile is an ingredient, never the job image.** It
  has no `ralphd-engine` in it, so `render_derived_dockerfile()` generates a
  recipe layering the engine and `pi` — at the version `container/Dockerfile`
  pins, copied rather than restated — onto it, and the derived tag is what runs.
  The base itself is neither probed nor run.
- **Three keys, one unit.** `image` (pin a finished image: no hash, no build),
  `base_image` and `dockerfile` are three answers to one question, so the most
  specific level that answers *any* of them settles all three — command line,
  then the `--template`'s `job.yaml`, then the registry `config.yaml`, then
  "build `ralphd:<hash>` from source". Two of the three at one level is a usage
  error (§10.7), since there is nothing to rank them by.
- **Build on a cache miss only.** The tag is `HASH_LENGTH` hex of a content
  digest over the inputs (`hash_image_inputs()`), so each build is one
  `docker image inspect` and a build only when that tag is absent; a repeat
  `start` on unchanged sources is a lookup and nothing else, and nothing is ever
  tagged `latest`.
- **Recorded, then reproduced.** `host.json` carries `IMAGE_RECORD_KEYS` — the
  `image` reference, the daemon's observed `imageId`, `imageSource`
  (`pinned` \| `cached` \| `built` \| `unhashable` \| `recorded` \| `default`),
  the `imageHash` it was tagged by, and `imageBase`/`imageDockerfile` for a
  derived image. That record is what lets `GET /status` and `ralphctl status` say
  which engine a run is *actually* on, and lets `resume` reproduce the image
  instead of re-resolving it from sources that have since changed (§10.2).
- **Staleness has four answers, not two.** `ralphctl doctor` reports `fresh`,
  `stale`, `missing` or `unknowable` — the last for a pin, for either of the
  other two namespaces, and for an install with nothing to hash — because a
  reference that cannot be compared to a source hash must never be reported as
  up to date. The same verdict is applied per live run against the image its own
  `host.json` records, which is the case the mechanism exists for: a job
  executing an engine that predates the fix it is being watched for.
- **An install with no checkout next to it still hashes.** The wheel ships the
  image inputs as package data (`ralphd/_image/`, `cli/image.py:
  PACKAGED_FILES`) and a build stages them plus the *installed* package into a
  temporary context laid out exactly like a checkout, producing the same
  `ralphd:<hash>` a checkout of that version builds. `doctor` names which of the
  two it found as `imageStaleness.inputs` (`checkout` \| `packaged` \| `none`);
  with neither, `start` warns and staleness stays `unknowable`.
- **`cli/image.py` is docker-free by construction.** It owns the declarative
  half — which files are inputs, what they hash to, the text of the generated
  recipe — while running builds, cache lookups and precedence live in
  `cli/main.py` (§3.5).

### 3.3 Host layout

Everything host-side about runs lives under one directory, `~/.ralphd/`, overridable in
full via `RALPHD_REGISTRY` (which is how the test suite gets a throwaway registry). Run
callbacks keep their own per-user directory outside it (below).

```
~/.ralphd/                       # the "registry" — RALPHD_REGISTRY overrides
├── config.yaml                  # registry-wide defaults (`ralphctl config`, §6.2):
│                                #   image, base_image, dockerfile, on_complete,
│                                #   default_llm_profile, network, auto_resume,
│                                #   price_strategy, model,
│                                #   thinking, input_timeout_min
│                                # plus the nested `pricing:` map, which
│                                #   `config set` cannot write (§8.6)
├── llm-profiles/<name>.yaml     # named LLM profiles (env/mounts/pi fragments)
├── templates/<name>/            # job templates: job.yaml + optional prd/skills/creds
├── runs/<run-id>/               # bind-mounted at /run/ralphd — the source of truth
│   ├── status.json              # engine-maintained: state, phase, approach, verdict,
│   │                            #   health, infraWait, schemaVersion, usage, reflect
│   ├── tasks.json               # agent-readable VIEW of the plan, refreshed on every
│   │                            #   authoritative write (task 004, requirement B, #202);
│   │                            #   never itself the engine's own source of truth
│   │                            #   (the AUTHORITATIVE plan is NOT in this directory at
│   │                            #   all -- see configs/<run-id>/record/ below)
│   ├── prd.md · composite-prd.md · notes.md · review-findings.md · debt.json · debt.md
│   ├── events.jsonl             # append-only event log, also fed to GET /events
│   ├── iterations/NNNN/{meta.json,output.jsonl}
│   ├── approaches/ · artifacts/ · steering/{NNN-*.md,.consumed.json} · waivers/NNN.json
│   ├── vigilant-verified.json   # legacy (pre-0.9) record: folded by the migration, deleted unless the fold is uncertain
│   ├── operator-termination.json# durable record of an operator abort/stop
│   ├── auto-resume.json         # crash-loop guard: attempts, lastAt, maxAttempts
│   ├── api.port                 # the TCP port the engine API is bound to (decimal digits and a newline), written atomically once the socket is listening; with `RALPHD_PORT=0` the only report of the kernel's choice (§9.1)
│   ├── host.json                # container id, port, apiUrl, the image record (§3.2), network, workspace
│   └── .lock
├── control/<run-id>/           # HOST-ONLY -- never bind-mounted into any container (task 003, #201)
│   ├── .control-token (0600)  # unconditional; the mutating-only gate's secret
│   └── .api-token (0600)      # only when --api-token was passed
└── configs/<run-id>/            # bind-mounted at /config, read-only
    ├── job.yaml                 # the job config as launched
    ├── prd.md                   # as handed to `start`
    ├── prompts/ · skills/<name>/ · creds/<name>.env · pi/{models.json,…}
    ├── llm-wiring.json (0600)   # resolved --llm env + mounts, for `resume`
    ├── env-wiring.json (0600)   # resolved --forward-env/--llm-env/--env pairs, ordered
    ├── run-secrets/ (0700)      # bind-mounted RW at /var/lib/ralphd/run-secrets: the
    │                            #   per-run petition MAC key store (§5.1.1's sibling)
    ├── record/ (0700)           # bind-mounted RW at /var/lib/ralphd/record: the
    │                            #   AUTHORITATIVE tasks.json, root-owned 0600 inside a
    │                            #   root-owned 0700 directory with only root-owned
    │                            #   ancestors above it in the container (task 004,
    │                            #   requirement B, #202) -- §5.1.1
    └── auto-resume.json         # host-side opt-in; never passed into the container
```

The split between `runs/<id>/` and `configs/<id>/` is load-bearing rather than
cosmetic: the run dir is history, it is mounted writable, and it must never contain
anything credential-shaped, while the config dir is job *input*, is mounted read-only,
and is exactly where the resolved-secret files (`pi/models.json`,
`llm-wiring.json`, `env-wiring.json`) live at `0600`. Because the config dir survives
a container's death untouched, `ralphctl resume` can reproduce the original wiring
byte-for-byte from files instead of from whatever the resuming shell happens to have
in its environment — replaying `llm-wiring.json`'s `env`/`mounts` first, then
`env-wiring.json`'s pairs in their original order, so a later duplicate name still
wins exactly as the original `-e` flags did.

**The callbacks directory** holds what a client machine knows about run callbacks. It is
one per user, across all registries: `~/.local/state/ralphd/callbacks/`, or
`RALPHD_CALLBACKS_DIR`. It has mode `0700` and every file in it `0600`, whatever the
umask. Nothing creates it before something is written or locked there.

```
~/.local/state/ralphd/callbacks/     # RALPHD_CALLBACKS_DIR overrides
├── registry.lock                    # held for every write or removal of the next two
├── registrations/cb-<8 hex>.json    # one registration: one command for one run
├── runs/<run key>.json              # one run file per run that has registrations
├── runs/<run key>.lock              # that run's launch lock
├── inboxes/<inbox key>.json         # one inbox, written only under its lock
├── inboxes/<inbox key>.lock         # the inbox lock
├── inboxes/<inbox key>.sh           # the script of that inbox
├── log · log.1                      # the log, each at most 1 MiB
└── log.lock
```

A **run** there is its state directory, resolved to a real path, plus its run id, so one
run id in two registries is two runs. An **inbox** is a command string, compared byte for
byte, across runs and registries. Both keys are SHA-256 digests. JSON files are replaced
atomically, so a reader sees a whole file, and carry `"schema": 1`; a file with a higher
number is neither read, overwritten nor removed, and is named in the log. The locks are
`flock`s, which the kernel frees when their holder dies, and a lock file is never replaced
or removed. No command and no trace of a callback is written into a run directory, a
config directory, `job.yaml` or a container. A workspace that contains the user's home
shows these files to the job, as it does every other file there.

**Reading a run's record for callbacks** (`cli/callbacks_reader.py`) is behind one call:
the wake-ups after a position, and whether the latest launch has ended. The wake-ups and
the fields handed out are the table of [docs/cli.md](docs/cli.md#run-callbacks-what-wakes-one-and-what-it-receives).
A **launch** is one job container of a run; the launches are given in order, each with the
size of the record when it began, and covers the record from there to the next one's. Its
one ending is an ending stored with the launch, else the first `state` event with an
ending's value in the part it covers; a stored ending follows all other events of its
launch.

- **The position** is the byte offset after the last complete line covered, the SHA-256 of
  that line and of the record's first line, and the number of launch endings covered. An
  ending not yet covered is handed out even when its line lies before the offset.
- Only complete lines are read; a half line at the end is left for the next look. A line
  that is not a JSON object, has no positive integer `id` or no string `type`, or is longer
  than 1 MiB is skipped and counted. JSON is meant strictly: `NaN`, `Infinity`, a byte order
  mark and bytes that are not UTF-8 make a line a bad one.
- `events.jsonl`, `host.json` and `operator-termination.json` are opened without following
  a symlink and only as regular files; anything else counts as missing, and so does one of
  the last two over 1 MiB. The engine never rotates or rewrites the record.
- **Cut or rewritten:** the line before the offset is no longer the one remembered but the
  first line is. The record is read again from the registration's start position, or from
  the beginning if that is gone, so events can be repeated, with the same ids.
- **Deleted:** the first line is a different one, or the run directory is gone. A record
  that was empty, or holds no complete line for the moment, is neither.
- **Stated limit:** a change further up that leaves both remembered lines in place is not
  noticed, and after a cut before the latest launch's offset an ending can be missed.

**Event ids** are `ev-` plus the first 24 hexadecimal characters of a SHA-256: for a line,
over the run (state directory and id) and the line's bytes; for an ending, over the run and
the launch's id. So an id is the same at every read and differs for one run id in two
state directories. An event's **time** is settled at its first read, from its `ts` or, when
that is no time with a zone or lies in the future, from the clock; it stays the same while
the event waits, also when the time in `ts` has passed since.

Run ids are `adjective-animal-HHMM` by default (`gen_run_id()`) or supplied with
`--run-id`. `ralphctl runs` is a scan of `runs/*/status.json`, newest first, with live
status merged in per run when a container answers. Nothing in the registry is a
database: every file is independently readable, and a missing or malformed one
degrades to a diagnostic rather than an error.

### 3.4 Sibling containers and the toolchain-in-a-sibling pattern

The image is deliberately thin on toolchains and the agent runs as non-root `agent`,
so a job cannot `apt-get install` a missing compiler. The heavyweight answer is a
derived image per job; the general answer is **run the toolchain work in a sibling
container with the host workspace bind-mounted**, which keeps the shipped image
unchanged. `ralphctl start --allow-docker` enables it by mounting the host docker
socket (`RALPHD_DOCKER_SOCK`, default `/var/run/docker.sock`) and adding its group via
`--group-add <gid>` computed at launch.

**That opt-in is root-equivalent, and there is no partial-trust variant.** A container
holding the socket can `docker run --privileged -v /:/host` and own the machine; the
non-root user and every other hardening measure stop mattering at that point. Socket
proxies that permit `run` at all permit arbitrary mounts, so the design does not
pretend otherwise: `ralphctl` prints a loud warning at launch, and the flag is for
PRDs trusted as much as an unsupervised shell on the same host.

The pattern the prompts teach whenever `--allow-docker` is in effect puts both files
in the *target* repo — `ci/Dockerfile` (a base image plus just that toolchain) and
`ci/run.sh` (a wrapper running an arbitrary command in a `--rm` sibling) — so the
setup is reproducible without the agent. `examples/skills/toolchain-sibling/` ships a
generic version as a mountable skill. Five details are load-bearing, each of them a
failure mode when omitted:

1. **Host paths only.** A sibling's `-v` is resolved by the *host* daemon, so every
   mount source must be `$RALPHD_HOST_WORKSPACE` / `$RALPHD_HOST_WORKSPACES` /
   `$RALPHD_HOST_RUN_DIR`. Mounting the container-local `/workspace` silently mounts
   an **empty** directory, and the daemon may auto-create it root-owned on the host.
   This is the most common mistake. `docker build` contexts are exempt — the CLI
   streams the context itself.
2. **`--user 1000:1000`.** The job container's `agent` and the host user are both uid
   1000; a default-root sibling leaves root-owned files in the workspace that the
   agent can afterwards neither modify nor clean up.
3. **A named cache volume** for the toolchain's download/build directories
   (`GOMODCACHE`/`GOCACHE`, `~/.cargo`, `~/.m2`), named after repo+toolchain and
   deliberately *without* the run label so it is shared across runs. The trade-off is
   "shared and long-lived" versus "per-run and explicitly deleted", never "shared but
   run-id-gated" — gating a shared volume on `$RALPHD_RUN_ID` makes the repo's own
   `run.sh` fail for every subsequent run.
4. **Networking.** Siblings get docker's default bridge network and ordinary internet
   for pulls and dependency downloads, regardless of the job container's own
   `--network` (which may be `host`). They neither need nor should be given the job's
   LLM gateway access.
5. **Sibling-only cleanup.** Every sibling carries `ralphd.role=sibling` in addition
   to the run label, which is the entire point of the `role` label:

```bash
# the only in-container cleanup form, ever:
docker rm -f $(docker ps -aq \
  --filter label=ralphd.run=$RALPHD_RUN_ID \
  --filter label=ralphd.role=sibling)
```

**Filtering on `label=ralphd.run=<id>` alone is forbidden inside the container.** The
job container carries that label too, so the one-filter form selects the container the
agent is running in: `docker rm -f` over it kills the run mid-iteration, discards that
iteration's work and transcript, and leaves the run dir recorded non-terminal with no
process to advance it. `$RALPHD_SELF_CONTAINER_ID` names the one id never to touch,
and the prohibition ships with the *reason* attached in every copy — prompt, skill
example, and docs — because an unexplained rule reads as optional advice to a capable
model. In-container cleanup is optional anyway: **reaping is `ralphctl`'s job.**

Host-side, the filter is the opposite by design. `_reap_siblings()` — used by
`ralphctl stop` and `ralphctl rm` — matches the **run label alone**, because there
"take this run down" genuinely includes the job container. It is best-effort and never
fails the command. `ralphctl doctor` reports stray labelled containers whose run id
has no registry directory, report-only. Reaping is containers only: labelled *images*
and *volumes* survive `stop`/`rm` deliberately, and anything the job left unlabelled
and detached outlives it — the daemon has no parentage notion to fall back on.

**The engine reaps its own siblings when the run ends (v0.38 E, #319).** The
reaping logic lives in `src/ralphd/siblings.py`, imported by both `ralphctl` and
the engine, so the two cannot drift. When a run reaches `succeeded`, `failed`,
`aborted`, `exhausted` or `timed_out` and the job has docker access (the
`RALPHD_HOST_*` coordinates `start --allow-docker` exports are present), the
engine removes every container labelled **both** `ralphd.run=<run>` **and**
`ralphd.role=sibling`, best effort, and emits one `siblings.reaped` event with the
`count` removed and an `errors` map of container id → message for any it could not
remove (a failed listing adds `error`). Unlike the host-side reaper it MUST add the
role filter: it runs inside the job container, which carries the run label too. An
unlabelled container, another run's sibling and the job container are never touched,
and a run without docker access makes no docker call and emits nothing. The reap
runs after the terminal state is on disk and never changes the outcome.
`ralphctl status` of a run that is not running (terminal or `exhausted`) asks docker
for the running `ralphd.run=<run>` containers and prints a `warning:` line with the
count when there are any; `--json` carries the count as `liveSiblings` (`null` while
the run is running or docker could not answer, `0` when none remain). Tested by
`tests/component/engine/test_terminal_sibling_reap.py`. Grandchild containers without the label stay
out of scope (#319 item 2).

### 3.5 Module map

| path | responsibility |
|---|---|
| `src/ralphd/__init__.py` | `__version__` and `API_VERSION` — nothing else. |
| `src/ralphd/ambient_home_allowlist.py` | Task 006 (#83 class, requirement C): the reasoned allowlist of every ambient-`$HOME` read left under `src/ralphd/` after every read that could take its home from its caller was moved to do so — one entry per surviving `Path.home()`/`os.environ["HOME"]`/`os.path.expanduser("~")` occurrence, path plus a one-line reason the ambient home is genuinely correct there. |
| `src/ralphd/collapse_index.py` | Task 020 (requirement G): the engine-owned side index recording prefix-collapse state (`text_seen`/`thinking_seen`/`toolcall_seen`) for one iteration's `output.jsonl`, written once per iteration by the engine's own end-of-iteration bookkeeping and never by any render path. One segment per reset line (`message_start`, `ralphd.iteration`), each recording where every flag first fires inside it, so a bounded reader resolves the flags at any byte offset without re-reading the transcript. Absence, truncation, an unknown version or a size mismatch all fall back to a plain scan — never an error, never a wrong render. |
| `src/ralphd/render_index.py` | Task 012 (v0.26 requirement C.1, #271): a successor side index beside `collapse_index.json` — `render_index.json`, one per iteration — that also records what a *bounded tail* needs: one checkpoint per raw transcript line (its byte offset, the cumulative count of pretty-rendered lines up to it, and `log_render`'s own render-state dict at that point), plus the same collapse segments `collapse_index.py` records (reusing its `_transitions`/`apply_transition` mirror of the renderer's own dispatch, so the two can never disagree). Unlike `collapse_index.json`, it is extended *while the iteration is still running*: `engine/runner.py`'s `pump()` — the one place `output.jsonl` is written live — feeds it every line through `LiveRenderIndex.feed` and periodically flushes it to disk (`LIVE_FLUSH_EVERY_LINES`, the base batch size). Task 012 (v0.27 requirement D.2, #275) schedules that periodic publish geometrically rather than at a fixed interval (`_next_flush_threshold`: the next publish is due once the checkpoint count has at least doubled since the last one, or grown by `LIVE_FLUSH_EVERY_LINES`, whichever needs more lines first), so the total records and bytes a whole iteration's live writer serialises grow linearly in the transcript's own line count instead of quadratically (each publish still rewrites the whole accumulated snapshot, but publishing at `every, 2x, 4x, ...` sums to a series bounded by `2x` the final count); `engine/loop.py`'s end-of-iteration bookkeeping then calls `write_index` once more as a belt-and-braces full rebuild. Task cure-01-01-4 (v0.27 PRD D.1 and D.2/D.3 together, DoD 4): that same geometric MAIN schedule leaves a growing UNPUBLISHED suffix between two publishes -- on the named PRD Q silent-prelude fixtures at prelude depths 1,000/1,700, large enough by itself to blow past the read-side bound below before the writer next republishes -- so `flush` also maintains a small side file, `TAIL_FILENAME` (`render_index.tail.ndjson`), appended to (never rewritten) every `LIVE_FLUSH_EVERY_LINES` checkpoints fed since the last MAIN publish or tail append, each append encoding only that one small batch (`_encode_checkpoint_columns`, the same column shapes `encode_index` uses for the whole file) so its own cost is O(batch), never O(total); a MAIN publish -- geometric or the end-of-iteration `force`/`write_index` rebuild -- covers everything any tail shard described and deletes the file at the same moment, so the SUM of every tail append across a whole iteration stays exactly one unit of work per checkpoint ever fed, however many times MAIN republishes. `load_index` decodes and appends every shard present, in order, to extend `checkpoints`/`transcriptBytes` past MAIN's own coverage, re-verifying the extended prefix's own tail exactly as it already verifies MAIN's; a tail file that is absent, or that exists but fails to decode or re-verify, simply leaves MAIN's own coverage as the answer, never a partially-trusted extension and never a reason to refuse the whole index. Its own `load_index` allows `transcriptBytes` to sit *behind* the transcript's current on-disk size (an ordinary, expected lag for a live iteration) — the caller treats the gap as an unindexed suffix to scan directly, never as reason to discard the index — but refuses one that claims to cover *more* than the transcript's actual size, or that is otherwise malformed, wrong-version or internally inconsistent. Beyond byte sizes (v0.26 requirements C.1/C.3, D.1): `load_index` now requires every checkpoint's `state` to carry EXACTLY `log_render.new_render_state()`'s own key set with correctly-typed values (never a bare `isinstance(state, dict)`), refusing a checkpoint whose `state` is missing a key, carries an unknown extra one, or holds a wrong-typed value — checked inside the containers too, on every checkpoint: boolean collapse flags, an object `tool_args`, a `tool_pending` object whose every value is a two-element `[name, args]` array with a string `name`, a string-or-`null` `open_tool_line`, and a `collapse_unresolved` array of strings — the shape that used to reach `log_render.render_to_text` (or `_state_from_json`'s hydration) and raise instead of falling back, and `bounded_tail` itself answers `None` rather than raising if a passed-in index's stored state still cannot be hydrated or rendered; and every checkpoint also carries `lineCrc32` (`zlib.crc32` of its raw line's bytes; an index without it — `version` 1 — is refused), against which `load_index` verifies a BOUNDED set of covered segments: `checkpoints[0]` (the transcript's first raw line, rendered from a fresh `new_render_state()`) and every segment lying wholly inside the covered prefix's last `VERIFY_WINDOW_BYTES` (128 KiB), rendered in order from the stored state just before that window. A segment matches only when its CRC-32, its rendered fragment count and the render state it leaves behind all equal its checkpoint's, so a stored `state`/`renderedLines` is re-derived from its predecessor's, never trusted blind; `bounded_tail`'s backward walk applies the same check to every segment it reads, and any mismatch refuses the index (the caller falls back to the exact full render). The resulting validity contract: a same-size rewrite or same-size replacement of the transcript is refused whenever it touches the first line, a line wholly inside that window, or a line the tail reads — every covered line when the covered prefix fits in the window — even when it would render identically; a valid append-only index is accepted and only its uncovered suffix is scanned, verification adding at most the first line plus `VERIFY_WINDOW_BYTES` to the tail's reads; and beyond the window too (task cure-01-01-4, the petition remedy for cure-01-03 criterion (1)) a same-size rewrite or replacement of any covered line the tail does not read is still refused, at no extra byte cost, by an engine-published identity/provenance witness rather than by reading the rewritten bytes, which the C.2 byte bound still forbids on a silent prefix: every index carries `transcriptInode`/`transcriptWitnessBytes`/`transcriptMtimeNs`/`transcriptCtimeNs` (the transcript's inode, size, mtime and ctime as of the moment the writer vouched for it) and a sticky `poisoned` flag; the engine's writer (`LiveRenderIndex.append`, the call `engine/runner.py`'s `pump()` makes for every line, and `write_index`) sets the transcript's mtime after each write to a provenance stamp derived from its inode and size; and `load_index` refuses, off one `stat()`, a poisoned index, a changed inode, a shorter transcript, a transcript at the witnessed size whose mtime OR ctime moved (task cure-01-03-2: an ordinary write that restores the original mtime via `os.utime` after a same-size in-place rewrite still moves ctime, which a normal write can never restore the way it can mtime, so checking ctime alongside mtime catches that rewrite too), and a longer one whose mtime is not the engine's stamp for its current inode and size. Before each write the writer checks the transcript is exactly as its own last write left it; the first time it is not, it poisons and republishes the index and never stamps again, so no later legitimate growth blesses a previously modified prefix (a writer that grows the transcript without `append` has broken the same chain of custody and poisons itself at its next publish). `bounded_tail` re-checks the witness after its own reads, so a transcript modified mid-read is refused rather than half-seen while the engine's own stamped appends in the meantime are not, and holds a passed-in (hub-cached) index to the same witness. Never written by a render path (`cli/log_render.py`, `log_merge.py`, `cli/ui_server.py`). Task 013 adds the read-side consumer, `bounded_tail(run_root, n)`. A checkpoint's `renderedLines` counts per-raw-line render fragments (a streamed text line spans many raw lines), so it rises on exactly the raw lines that print anything; checkpoint `state`s are deep copies, never shared with the live render state. `bounded_tail` builds the latest iteration's output from its end backward — the unindexed suffix a lagging live index does not cover yet (read in full, seeded from the last checkpoint's `state`), the synthesized "end" boundary once the iteration has finished, then the covered prefix's printing raw lines newest first, each located by binary search over `renderedLines` and re-rendered from its predecessor checkpoint's `state` — until the captured text fixes the last *N* lines. Bytes read are those printing lines plus the unindexed suffix, never the silent (recognized-but-nothing-rendered) transcript between them and the transcript's end, and the result equals the full render's last *N* lines. Returns `None` (never a wrong-but-plausible answer) when this one iteration cannot answer by itself: no valid index, a transcript that re-renders differently from its index, or fewer than *N* lines in the iteration. Task 015 (v0.26 requirement C.4, #271/#272) adds `bounded_tail`'s own `index=` keyword (an already-built index a caller passes in INSTEAD of `load_index`'s on-disk read, so a hub-owned cache built off a genuinely absent on-disk index can still be served through the exact same walk) and `latest_iteration_cache_key(run_root)` (the `(iteration number, transcript byte size)` pair `cli/ui_server`'s own cache keys its entries by, alongside the run id). Task cure-01-04 (v0.26 requirement C.2, DoD 3) extends `bounded_tail` past its own "fewer than *N* lines in the iteration" case: reaching the latest iteration's own byte 0 with still fewer than *N* lines no longer answers `None` (which used to send the whole caller straight into an unbounded rescan for an answer already fully known) -- it prepends that iteration's own genuine `ralphd.iteration` "start" boundary line (`_one_iteration_tail_text`, factored out of the single-iteration body this task replaces) and tries the PRECEDING iteration the identical way, purely off ITS own `render_index.json`, and keeps walking backward through however many iterations this run has. Reaching the run's very FIRST iteration's own byte 0 still short of *N* lines means there is genuinely no more history anywhere, indexed or not, so `bounded_tail` returns every line the run ever rendered instead of falling back; any iteration in the walk lacking a valid index (or disagreeing with one) still answers `None`, exactly as a single absent index always has. Every iteration but the latest is always read from its own on-disk index -- the hub's `index=` cache only ever describes the latest one. Task cure-01-02-2 (v0.26 requirement C.4, D.1; DoD 3) adds `bounded_tail`'s own `on_missing=` keyword: a callback invoked with an iteration number whenever this backward walk needs that iteration and finds no usable index for it (neither passed in via `index=` nor on disk), called BEFORE the walk gives up and answers `None` -- returning a fresh dict from it lets the walk retry that one iteration exactly as if `load_index` had found it on disk, so a hub-owned cache can now cover EVERY iteration a tail's walk needs, not merely the latest one `index=` alone ever could. Returning `None` from `on_missing` (declining) is exactly the old behaviour: the walk answers `None` and the caller's own unbounded fallback runs. Task 013 (v0.27 requirement D.1, #275): the file is written in a compact encoding (`version` 5, `encode_index`/`decode_index`, section 11.4) — each distinct checkpoint state stored once in `states`, `checkpoints` as parallel `byteOffsetDeltas`/`renderedLinesDeltas`/`stateIds`/`lineCrc32` integer arrays — because `load_index` reads it whole on every tail call -- so the index-read cost scales with the raw transcript lines before the tail in every iteration the walk touches, silent lines included, not with the tail alone -- and a whole tail call reads at most 1,000,000 bytes for the fixtures `tests/component/hub/test_tail_whole_call_read_bound.py` measures, not as a general guarantee across every transcript or history; the in-memory shape above is what `decode_index` returns. Task cure-01-01-4 (v0.27 PRD D.1 and D.2/D.3 together, DoD 4) extends that same bound to a read taken WHILE the iteration is still active, between two MAIN publishes -- `tests/component/engine/test_d1_real_pirunner_active_iteration_reads_within_cap.py` drives the real `engine/runner.py` `PiRunner.run` (a genuine subprocess, kept alive before its own EOF) through the named silent-prelude fixtures and reads through `ui_server.rendered_log_lines`'s own two surfaces, first and repeated, staying inside the same bound and rendering the exact same last two lines the full renderer does, because `load_index` now extends MAIN's own coverage with `TAIL_FILENAME`'s shards (above) before falling back to any raw suffix scan. Task 004 (v0.27 PRD D.2/D.3 together, #275): each entry in `states` is itself stored incrementally -- the first in full, every later one a diff (`_diff_state`/`_encode_states`) against the entry immediately before it in the same array, `tool_args`/`tool_pending` diffed key by key rather than copied whole -- because those two dicts grow by one entry per in-flight `toolCallId`, so a transcript with many `tool_execution_start` events never matched by their `tool_execution_end` left every distinct state's own full copy growing with however many calls were open, costing O(distinct states squared) bytes in total; `TAIL_FILENAME`'s own shards diff their first entry against `base_state` (the checkpoint immediately before that batch) rather than resetting to a full copy at every shard boundary. `tests/component/hub/test_render_index_linear_writer.py` drives the real writer through a text-only control, matched tool start/end pairs and never-ended tool starts alike, at 200/400/800 transcript lines, asserting every doubling at most doubles the total bytes and records `render_index.json` and `render_index.tail.ndjson` together publish. Task 005 (v0.27 PRD D.1, #275) extends the whole-call bound past the exact byte a real subprocess happens to publish at: `tests/component/hub/test_live_logs_prefix_read_bound.py` truncates PRD Q's canonical fixture and both silent-prelude depths to one line short of their own full transcript and to 35%, 60%, 83% and 97% of their own raw line count, and reads each prefix through `ui_server.rendered_log_lines` on both surfaces, first and a repeated request, once against the live writer's own published `render_index.json`/`render_index.tail.ndjson` for that exact prefix (fed through `LiveRenderIndex.append`/`.flush` one raw line at a time with no final forced flush, exactly `pump()`'s own cadence, so the writer's own on-disk state genuinely lags MAIN's geometric schedule the same way a real still-running iteration's does) and once against `write_index`'s from-scratch rebuild of the identical bytes -- each of those both with no `collapse_index.json` at all and with a finished iteration's `collapse_index.json` left stale for the prefix -- every one of those reads stays at or under 1,000,000 bytes and renders the full renderer's own last two lines of that exact prefix exactly. `resolve_flags_at_offset(itdir, cut_offset)` answers `collapse_index.resolve_flags_at_offset`'s three collapse flags off this index's own validated checkpoints (`None` when `load_index(..., verify_bytes=False)` refuses it -- every structural check and the identity/provenance witness, without the windowed byte re-verification); `log_merge.merge_entries_tail` consults it whenever `collapse_index.json` exists but fails to validate, so that case reads this index plus any unindexed gap before the cut instead of scanning every transcript byte before it. |
| `src/ralphd/log_merge.py` | The one implementation of "a run's transcript": `iterations/NNNN/output.jsonl` in order, wrapped in synthesized `ralphd.iteration` boundary lines. Imported by the engine's `GET /logs` snapshot path *and* by host-side readers straight off the run dir, so both emit byte-identical lines. Scrubbing is an injected callback, never assumed. |
| `src/ralphd/siblings.py` | v0.38 E (#319): sibling-container reaping shared by `ralphctl` and the engine. `run_filter_args` builds the label filter (the run label alone for `ralphctl stop`/`rm`; run label plus `ralphd.role=sibling` for the engine, which runs inside the job container), `list_containers`/`reap_siblings`/`live_container_count` take an injected docker `runner` (`docker_runner()` in production, a fake in tests), and `engine_has_docker_access` gates the engine's terminal reap. |
| `src/ralphd/prompts/planning.md` | Planning phase: read the PRD, draft a file-borne `plan-proposal.json`, report a pointer plus the notes' `## Standing rules` block content through the `planning` contract (§4.2, §5.1), decide scope and optional `dependsOn`/`priority`. Its plan-building practices plan no paperwork: no task's deliverable is a tracked report, record, close-out, audit, evidence or re-take document; every implementation task names a test that fails if its behaviour is absent; closures are proven by an issue comment naming the commit and the test node; the tail is work → closures → sweeps, with nothing committed after the final sweep; run evidence goes to the run's artifacts directory, never into a commit; and the spec is updated in the same task as the behaviour it describes. |
| `src/ralphd/prompts/worker.md` | Worker phase: the one-task-per-iteration rule with its reasons, the task pick rule, credential handling, and the sibling-cleanup prohibition. For a cure task (`state.is_review_cure`, the one predicate: a `review-cure`-origin task, or -- whatever its own `origin` -- a task whose `supersedes` chain reaches a review-cure task of the current cure pass, PRD v0.42 A.2), `LoopSupervisor._worker_assignment_extra` folds a "## Fixing a review finding" section into the dispatched prompt (via `build_prompt`'s own `extra` parameter): fix the CAUSE the task's own `successCriteria` names (the finding's `cured_when` verbatim, when the finding carried one), write and pass at least two cases of the same rule the finding did not list beside the finding's own examples, and petition rather than ship a fix narrower than `cured_when`. A replacement keeps its own `successCriteria` (authoritative) and the section renders the root cure's id (`state.root_cure_task_id`), its `cured_when` (from `cure-lineage.json`) and its probe history -- the recorded `task.verify_rejected` reasons of every task on its lineage (`state.review_cure_lineage_ids`: the replacements, a later pass's cure that reopened the finding, the root), `validationNotes` as the fallback. Where an operator `amend` ruling replaced or waived a cure's `cured_when` (`state.effective_cure_criteria`: the nearest ruling on the `supersedes` chain up to the nearest review-cure task, two hops included, never past a reopen to an earlier pass's cure), the section presents the original as HISTORICAL and the ruling's version -- or none, for a waiver -- as the rule (PRD v0.43 A.4), and every closing directive (fix the cause, two more cases of the rule, petition a conflict, no known gap) names that rule: the ruling's version under a `replace`, and under a `waive` none of them -- the worker is told instead not to write, test or petition cases of the waived text and to finish against the rest of its criteria (`LoopSupervisor._cure_worker_directives`). Absent for a task that is no cure and when no task is selected at all. For every task (PRD v0.42 A.4) the prompt also forbids reporting `complete` while the worker knows of a case the criteria reject: it fixes the case, splits the task or petitions; the cure section says it again. |
| `src/ralphd/prompts/review.md` | Review phase: independently re-check every PRD requirement, re-verify criteria flagged as edited after a validation failure, report `{"verdict": "verified"}` or `{"verdict": "rejected", ...}` and write findings on rejection. Checks the product spec (`SPEC.md`, the user docs) against live behaviour, where the PRD's changes are described there, and treats a contradiction as blocking; numbers and claims in any other prose (commit messages, notes, issue comments, run artifacts, tracked reports) are neither evidence nor grounds for rejection. Never fix anything. When at least one `cure-lineage.json` entry naming the approach under review has `kind: "granted"` (`state.insert_cure_tasks`'s own `pass_kind`, written by review's own granted cure pass or the peer verdict gate's -- never by `kind: "remedy"`, a REFUTED-petition remedy insertion, which appends to the SAME `passes` list but is never itself a cure pass and, landing after a granted pass, never replaces or narrows what this section reads: cure-01-01/VG-01) -- `LoopSupervisor._confirmation_review_context` (v0.27 requirement B.1/B.2/B.3, #274, task 005) folds a "## Confirmation review" section into the dispatched prompt, built entirely from `cure-lineage.json` (task 004): every blocking finding of that most recent GRANTED entry (`LoopSupervisor._latest_granted_cure_pass`), named by the id of the cure task `insert_cure_tasks` built for it (e.g. `cure-01-02`), with its `clause` and `cured_when` (`unknown` for a cure recorded without one, never `None`); the diff range to check (`LoopSupervisor._render_diff_range`, PRD v0.42 A.3): `<preCureHead>..<current HEAD>` (that pass's own `preCureHead` to the workspace's live HEAD) when the workspace root is a git checkout, otherwise one `<path>: <pre>..<head>` line per git checkout directly under the workspace (the pass's `preCureRepoHeads` against each checkout's live head), where an endpoint that did not resolve -- an empty repository, a git failure, a 0.41 record that kept only the singular head -- renders as `unknown`, never `None`, and a workspace with no resolvable head at all states that the range is unknown and emits a `diff_range.unknown` warning event naming the workspace; the three checks, in this order — each listed finding closed at the level of its rule, the diff range breaks no requirement it touches, the tier suite named by the PRD is green at HEAD (run once) — and the rule not to re-audit a requirement the diff range did not touch. The same section states review's own confirmation-review-only linking obligation: every blocking finding it files must carry `reopens` (one of the listed cure task ids, naming a still-open finding) or `regression: true` (a failure caused by a change inside the diff range); a blocking finding carrying neither field is downgraded to residual (`review.finding_downgraded`, v0.27 requirement B.3, #274, task 006: `LoopSupervisor._review_findings_channel` applies `findings.apply_confirmation_review_downgrade` to the list it returns, so `_review_contract_ladder` -- which runs before `_review_verdict` -- and every later reader judge the post-downgrade severities, and a `verified` claim beside an unlinked blocking finding is no contradiction to re-ask over); an exposed secret and a requirement whose behaviour is absent altogether stay blocking regardless (`findings.confirmation_review_exempt`, its two `always_blocking_exception` values, `"exposed_secret"`/`"absent_behavior"`). Absent entirely for a first review of an approach with no GRANTED `cure-lineage.json` entry yet, and rebuilt identically from disk by a resumed process (nothing here is held only in memory). |
| `src/ralphd/prompts/task-verify.md` | Vigilant-mode per-task verification against `successCriteria`, reporting through the `verify` response contract (task 118) instead of a `<task-verified>id</task-verified>` sentinel. Rejects only on substance: an absent or wrong deliverable, a red named test, a spec that contradicts the live code, a named command never run, or an exposed secret; prose outside the spec is never a rejection ground. For a cure task (`state.is_review_cure`, as in the worker row above; task 003/A.3 and PRD v0.42 A.2), `LoopSupervisor._verify_task_extra` folds a "## Checking the rule, not just the listed cases" section into the dispatched prompt (via `build_prompt`'s own `extra` parameter): the task's own `successCriteria` above is the finding's own `cured_when` verbatim, and before validating, the verifier must try at least one case of the same rule that is NOT taken from the finding's own evidence and NOT taken from any test the worker added, rejecting if that case still fails. For a replacement the section also renders the root cure's id, `cured_when` and probe history beside the replacement's own criteria; an operator `amend` ruling that replaced or waived a cure's `cured_when` is presented as the rule (or none, for a waiver) and the original as historical, as in the worker row (PRD v0.43 A.4); the own-case step then constructs its case from the ruling's version under a `replace`, and under a `waive` is replaced by an instruction to construct no case of the waived text and never reject on it (`LoopSupervisor._cure_verify_directive`). Absent for a task that is no cure. For every task (PRD v0.42 A.4) the prompt tells the verifier to reject at once a completion whose own final message discloses a case the criteria reject, citing the disclosure and exploring no further; `LoopSupervisor._worker_final_message_context` carries that message into a "## The worker's final message" section: a bounded tail (`WORKER_FINAL_EXCERPT_MAX_CHARS`) recorded as `workerFinalExcerpt` in the meta.json of the worker iteration whose `complete` was applied, with the transcript path. The engine only carries the text and never scans it for a phrase. For a task whose `validationAttempts` is above zero (PRD v0.43 A.1) `LoopSupervisor._verify_task_extra` adds a "## Why the previous verify rejected this task" section carrying `validationAttempts` and the task's current `validationNotes` -- the reason the engine wrote at that rejection -- cut to its last `VERIFY_PRIOR_NOTES_LIMIT` (4000) characters with a marker when something was cut, so the verifier re-checks that ground first; its presence is the signal, and a first verify, or a reopened task whose counter was reset while its old notes remain, carries no such section. |
| `src/ralphd/prompts/reflect.md` | Post-terminal self-reflection: analyse the run and write a report plus an optional prompt/skill diff to `artifacts/reflection/`, touching nothing else, reporting through the `reflect` response contract (task 121) instead of a bare `<promise>REFLECTED</promise>` sentinel. Builtin-only — not in `PROMPT_NAMES`, so not overridable via the prompts API. |
| `src/ralphd/prompts/steer.md` | v0.14 requirement G (#98, task 009): the `steer` hat's prompt. Reshapes state (inserts/updates/deletes tasks, amends the standing rules) in response to unsettled operator steering; writes no code, holds absolute top priority over any pending/validation-failed task, and reports `{"settled": ..., "notes": ...}` -- never a claim about whether the tasks it touched will pass. Builtin-only, like `reflect.md`. |
| `src/ralphd/prompts/prd_brief.md` | v0.40.2 (§4.8): the `brief` hat's summariser prompt. Compresses the run's PRD (the composite PRD after a replan, whose "Previous attempt history" earns a lessons section) into a 600-1200 word orientation brief with fixed sections; uses no tools and writes no file. Builtin-only (mount-overridable, not in `PROMPT_NAMES`), like `reflect.md`. |
| `src/ralphd/prompts/plan_review.md` | v0.14 requirement K (#101, task 018): the opt-in (`peer_plan_review: false` by default) peer plan-review gate's prompt -- runs once after planning, before the worker touches a task, and either approves the fresh plan or objects with findings that route back into a bounded planning revision (`peer_plan_review_max_revisions`, default `2`). Its objection grounds include a paperwork task (a tracked report or record as the deliverable) and an implementation task with no behaviour-failing test. Builtin-only. |
| `src/ralphd/prompts/verdict_gate.md` | v0.14 requirement L (#101, task 020): the opt-in (`peer_verdict_gate: false` by default), genuinely BLIND peer verdict gate's prompt -- runs once per approach after review's own `verified` verdict, handed only the finished work and the PRD, never the reviewer's reasoning or verdict, and either approves the run's exit or rejects it back into a new approach. Builtin-only. The blindness is an HONOR-SYSTEM limit, not a technical wall: nothing stops the agent subprocess from reading `iterations/`, `events.jsonl` or `output.jsonl` anyway, and nothing in the harness prevents that read before it happens -- so v0.17 requirement D.5 (#125 A) adds a post-hoc check instead (`state.detect_verdict_gate_peek`, called from `LoopSupervisor._record_verdict_gate_peek` at both call sites) that flags a tool call whose arguments mention any of those three paths as a `verdict_gate_peek` event plus a `verdictGatePeeks` entry on the run's status document: a peek is DETECTED after the fact, never PREVENTED, and the flag is a RECORDED OBSERVATION, never a verdict override; see `test_verdict_gate_peek_task020.py`. The prompt asks for `cured_when` on every curable blocking finding in review's own words and examples (v0.42 A.1): a gate cure task's `successCriteria` is that text, never a rewrite of the finding's clause and evidence. |
| `src/ralphd/prompts/judge_retry.md` | The bounded-budget wording appended to a judging hat's retry prompt (`LoopSupervisor._dispatch_verdict_gate`): the previous attempt ran out of output budget, so the hat must emit its verdict payload within a bounded investigation. Never part of a first attempt's prompt. |
| `src/ralphd/engine/main.py` | Entrypoint and startup order: argparse-only `--help`/`--version`, run-dir `flock`, `schemaVersion` check, creds/skills placement, redaction-set build, PRD copy, then `LoopSupervisor.run_job()` + `uvicorn` in one event loop. Owns the `on_complete_cmd` hook and the process exit codes. |
| `src/ralphd/engine/config.py` | `JobConfig` (every budget, flag, timeout and retry knob, with its default and `RALPHD_*` override) and its `effective()` view for `GET /config`; the container path constants; the overlay → `/config` → builtin resolution order (`overlay_or_config`, `overlay_write_path`); per-hat model resolution (`model_for`, `MODEL_HATS`) and the retired-knob migration (`_migrate_legacy_model_config`, task 006). |
| `src/ralphd/engine/state.py` | The run directory as an object: paths, atomic write-then-rename JSON, `status.json` merge-patch updates, `events.jsonl` emit (scrubbed), the `.lock` flock, iteration directories and `max_iteration_number()`, steering inbox and consumed marker, the legacy vigilant-verified migration, operator-termination record, schema-version policy, the hardened `tasks.json` read (`read_tasks_doc()` → `TasksRead`, §5.3), and the shared duration/time/cost/approach/task-count/image formatters both sides render with. v0.27 requirement B.4 (#274, task 007): `root_cure_task_id` follows `tasks[].reopensCureTaskId` from any cure task id back to the root cure task its whole reopen chain descends from -- the identity `LoopSupervisor._review_cure_pass_available`'s confirmation-review comparison and `findings.reopened_root_finding_ids` both resolve through, never through a finding id's spelling or its `clause` text. |
| `src/ralphd/engine/loop.py` | `LoopSupervisor`: the whole loop. Approaches and composite PRDs, per-phase prompt assembly, budget accounting and refunds, vigilant verification, criteria fingerprinting, the stagnation and instant-failure guards, the infra-retry wrapper and outage-budget episode clock, the budget-hold (`exhausted`) freeze path, steering application, pause/interrupt/abort/retry gates, the live `tasks.json` poller, and reflection. |
| `src/ralphd/engine/transitions.py` | The declared FSM table (§4, task 008/014): states, legal transitions, guard-predicate names and per-hat entries as one data structure, with vigilant and non-vigilant as two variants of it (`VIGILANT_DELTA`), plus `TransitionExecutor` — the one code path that walks the table and refuses an illegal move — and the router's declared per-state fallback (`ROUTER_FALLBACK`). |
| `src/ralphd/engine/tiers.py` | Task 012 (#68 half 2, requirements E/J): the three-tier vocabulary (`trivial < normal < hard`) with `escalate_tier`/`step_down_tier` as the only ordering moves, and `resolve_bundle` — the pure `(hat, effective_tier, host_map) -> HatBundle` resolver, no I/O, no clock, never touching `transitions.TABLE`. `default_host_map` is the one place a `JobConfig` is consulted, delegating to `JobConfig.bundle_for` rather than opening a second model-resolution pathway. Applied at the single dispatch call site in `loop.py` (task 016), never inside the transition table itself. |
| `src/ralphd/engine/scheduler.py` | Task 115 (#60, requirement C/F): the pure task-selection algorithm (`select_next_task()`) -- validation-failed first, then in-progress, then the `dependsOn`/`priority`-aware pending scheduler, else `None` (the pending step gated on the open plan phase when given the `phases` list, v0.37) -- mirroring `worker.md`'s documented pick rule. Wired into `loop.py`'s `_step_worker` (task 116): the harness runs it and writes the pre-spawn `in-progress` claim itself, before the worker subprocess ever starts (§4.1). |
| `src/ralphd/engine/router.py` | The harness's single constrained question for a state whose next legal edge is not decidable from disk alone (task 018): deterministic-first (never asks for a state with ≤1 legal edge), one JSON question validated against the table and a schema, bounded by a timeout, falling back to the table's declared choice rather than ever accepting an illegal transition. |
| `src/ralphd/engine/prd_brief.py` | v0.40.2 (§4.8): the PRD brief. `ensure_brief` returns the cached `prd-brief.md` when `prd-brief.json` records an `ok` brief for the current PRD's SHA-256, else asks the `brief` hat once (fail-open: an exception, an empty answer or one under 100 words records `status: failed`, emits `prd_brief.failed`, and is never retried for that hash in the same process; a spend-cap refusal propagates); `render_section` builds the per-hat `## The big picture: PRD brief` section the worker, task-verify and steer prompts carry. Holds no engine state. |
| `src/ralphd/engine/contracts.py` | The one validator every hat response contract goes through (task 009, fact 16/#65): per-hat JSON schema declared beside its table entry, `validate_payload()`/`validate_against()` as the sole check, so there is exactly one re-derivation of "does this payload match its schema" in the whole codebase. |
| `src/ralphd/engine/hat_tools.py` | Task 033 (operator-inserted scope, #114): the steer hat's tool surface WIRED LIVE. `STEER_WIRED_TOOLS` is the one declaration of what the hat can call -- `state.STEER_HAT_TOOLS`'s four entries (never re-listed here) plus `context-read`/`context-write` over the run-context files -- and `extension_source()` renders it into the generated `pi` extension (`pi.registerTool()` per entry, each declaring via `parameters_source()` exactly the top-level keys of its own documented usage payload -- the schema the live tool accepts is the payload `prompts/steer.md` tells the hat to send, and the call is forwarded verbatim) the steer iteration alone is launched with (`LoopSupervisor._hat_extensions` -> `PiRunner.run`'s `-e`), so the registered set cannot drift from the wired set. `SteerToolBroker` is the only thing that EXECUTES a call, in the engine process (the uid that owns `tasks.json` under the #60 privsep boundary), over a request/response spool under `<run>/hat-tools/` that the hat writes into and reads answers from: every applier guarantee therefore holds unchanged (`state.apply_task_status_change` for a `status` key with its documented refusal diagnostics, `origin=steer`/`status=pending` on an insert, a delete refused while another task's `dependsOn` names the target), `tasks.json` is readable but never writable through `context-write`, and every served call emits `steer.tool_call` while every write also emits `steer.context_write` naming the file and the steering entry that caused it. `call()`/`main()` are the hat-side client the extension shells out to (`python -m ralphd.engine.hat_tools <tool>`), so the protocol is written down exactly once; a call nothing serves times out into an answer, never a hang. The same tools run on the `claude-code` harness: `json_schema()` renders each tool's parameters as JSON Schema from the same `_TOOL_PARAMS` declaration, `sdk_tool_specs()` adds the `extension_source` description, `LoopSupervisor._hat_tool_names` hands the live broker's names to the runner, and the wrapper serves them as in-process SDK tools (`mcp__ralphd__<name>`) whose handlers relay through the same spool and broker, so the scope per hat and every applier guarantee are the same on both harnesses. A `codex` hat reaches the same tools through the stdio MCP relay `ralphd.harness.codex_mcp` (`[mcp_servers.ralphd]` in the wrapper's `config.toml`), which relays through `hat_tools.call` identically. |
| `src/ralphd/engine/findings.py` | The structured findings channel beside `review-findings.md` (task 001, requirement A, #110): `FINDING_SCHEMA` (`severity` enum `blocking|residual`, `curable` bool, `clause`, `evidence`), validated per-element through `contracts.validate_against` — no second validator — and round-tripped through the `review-findings.json` sidecar (`write_findings_json`/`read_findings_json`). The markdown channel is kept unchanged. `compute_verdict` (task 002, requirement A.2, #110) is the ONE place that reduces a findings list to `"rejected"`/`"verified"` from its severities alone — `LoopSupervisor._review_verdict`/`_review_contract_ladder` (`loop.py`) are its only callers; the rubric default and the prompt update stay later tasks. `all_blocking_findings_incurable` (task 005, requirement B, #111) is the ONE place that answers whether a rejection's blocking findings are ALL incurable — it takes the findings list alone (no run dir, no workspace path), so curability stays asserted by review only; the rejection ladder's incurable trigger reads it. v0.27 requirement B.3 (#274, task 006): `FINDING_SCHEMA` also declares two more optional fields, `reopens` (string) and `regression` (boolean) — a confirmation review's own linking obligation (see the `review.md` row below) — and `apply_confirmation_review_downgrade`/`confirmation_review_downgrade_candidates`/`confirmation_review_exempt` implement the downgrade rule itself: every `severity: "blocking"` entry carrying no `reopens` value that RESOLVES to one of the current confirmation section's own listed cure task ids (cure-01-02-2, PRD B.3/B.5: `listed_cure_task_ids`, `LoopSupervisor._confirmation_review_listed_cure_task_ids` -- the most recent granted pass's own `findings` keys; an unrelated or unresolved string is treated exactly like no `reopens` at all, never a bypass), carrying no `regression: true` either, and not exempt (an exposed secret or an absent-behaviour finding -- cure-01-03, PRD B.3, DoD 2: asserted explicitly by review's own optional `always_blocking_exception` field, `"exposed_secret"` or `"absent_behavior"`, never inferred from incidental use, or incidental absence, of the bare words "secret"/"absent" in the finding's own `clause`/`evidence` text), is replaced by a copy carrying `severity: "residual"` instead. Called from `LoopSupervisor._review_findings_channel` (every reader's one source of the list -- the contract ladder, `_review_verdict`, the post-verdict readers), guarded on `LoopSupervisor._is_confirmation_review()` and on the read not being a mid-run adjudication episode or mid-plan review (`mid_run=True`), which emits `review.finding_downgraded` once per downgraded entry per review pass. v0.27 requirement B.4 (#274, task 007): `reopened_root_finding_ids` resolves a confirmation review's reopened findings to their roots by identity (since v0.36 requirement C.2 a same-set or superset of roots no longer refuses a cure; it spends one round and cures while rounds remain) -- every blocking finding's `reopens` cure task id, followed back through `state.root_cure_task_id` to its root finding, never through a `clause` string. |
| `src/ralphd/engine/answer.py` | The pure half of answering an `awaiting_input` findings park (v0.36 requirement C, §4.1, §10.4): `plan_answer()` takes the parked `inputQuestion` and the operator's choices (waived and accepted finding ids, cure rounds K, approaches to grant) and names the outcome -- `verified`, `cure` or `next_approach` -- or raises `AnswerRefused` with the message and status the API answers with. `LoopSupervisor.answer()` is the one writer that carries it out for `ralphctl answer`, `POST /answer` and the hub panel |
| `src/ralphd/engine/ladder.py` | The one rejection ladder's pure half (v0.36 requirement B, §4.2): `decide()` takes whether budget is left, the blocking findings, the stored waivers, whether a finding is incurable, the reviewer's escalation and whether the cure rounds are spent, and names the step -- `exhausted`, `waived`, `park` (with its `inputQuestion` trigger) or `cure`. `LoopSupervisor._run_rejection_ladder()` gathers the facts for `review` and `verdict_gate` alike and carries the step out |
| `src/ralphd/engine/petitions.py` | Task 065 (requirement N.6, #150): every reader/writer below takes an optional `run` handle; every `LoopSupervisor` production call site passes its own run, so a filing and its adjudication both land in `RunDir.petitions_file` (`<run dir>/petitions.md`), never a tracked workspace file -- `run=None` (every pre-existing test fixture) keeps the historical behaviour below byte-for-byte. Task 010 (requirement C, #112): parses every `<wave>-petitions.md` file under the WORKSPACE's `artifacts/reports/` (`docs/petition-format.md`'s own convention, task 009) into petition dicts (`obligation`, `type`, `evidence`, `adjudication`, `remedy`), finds the OPEN ones (no `Adjudication` field yet), and renders them as a named review-prompt context block (`petitions_review_context`) -- the same treatment `LoopSupervisor._operator_amendment_review_context` gives an operator ruling, joined at the same `_review_extra_context` seam via `LoopSupervisor._petitions_review_context`. Does not adjudicate anything itself -- only review does, through the `petition_adjudications` field `HAT_SCHEMAS["review"]` now accepts. Task 011 (requirement C.3/C.4, #112) adds the run-scope persistence layer: `record_confirmed_adjudications`/`read_confirmed_adjudications` (an authenticated JSON at `RunDir.petition_adjudications_file`, written ONLY by `LoopSupervisor` -- never a worker or review hat process -- through `privsep.write_root_owned_json`, carrying a keyed HMAC-SHA256 over a per-run secret that NO file under the (agent-owned) run dir holds -- it lives in the engine PROCESS's memory for the episode (`_authority`), plus, only where `privsep.separated()` or `$RALPHD_RUN_SECRETS_DIR` names one, a root-owned 0600 file in a root-owned 0700 store OUTSIDE the run dir (`key_store_dir`) so a later episode can still authenticate -- plus an append-only `events.jsonl` witness line per write (`petition_adjudications_recorded`) and the engine's own in-memory memory of the last MAC it wrote, which is the tamper-evidence property: an unkeyed digest stored beside the data it covers is recomputable by anyone who can write the file, and so is a keyed MAC whose key sits in the same agent-owned tree), `confirmed_obligations` (the normalised set, or an empty set + `tampered=True` on any of: a sticky prior `petition_adjudications_tampered` detection, a missing/malformed record the engine did announce writing, a keyed-MAC mismatch, an unkeyed-digest mismatch, a MAC other than the last one this engine process wrote, or a witness mismatch; a record this episode holds no key for at all is read as EMPTY with a `petition_adjudications_unauthenticated` event and is NOT tampering, since destroying trust in the record only ever removes exemptions), `settled_obligations` (#209 §5: the same normalised set over CONFIRMED **and** REFUTED entries, with the identical tampered-means-empty posture, read by `open_unconfirmed_petitions`/`petitions_review_context` alone so an obligation review already ruled on either way is not re-presented as OPEN to a later review pass -- suppression of a rehearing, never an exemption, and never a deletion: the entry, its remedy and its `petition_refuted` event all stay), `downgrade_confirmed_findings` (recategorises a matching `blocking` finding to `residual`, applied inside `LoopSupervisor._review_findings_channel` for every caller), and `tamper_review_context` (surfaces a detected tamper to review's own prompt as a mandatory blocking finding). Task 012 (requirement C.1, #112) adds `duplicate_petition_obligations`/`duplicate_petition_findings`: every normalised obligation with MORE THAN ONE filed petition section across every `<wave>-petitions.md` file (a duplicate filing, or a re-filed petition whose earlier filing was already `REFUTED` -- `docs/petition-format.md`'s single rule covers both) is purely structural, so the engine detects and reports it directly as a `severity: "blocking"` finding, APPENDED unconditionally inside `LoopSupervisor._review_findings_channel` regardless of what review's own findings.json said; `duplicate_petitions_review_context` names the same fact in review's own prompt via `LoopSupervisor._duplicate_petitions_review_context`, joined at `_review_extra_context`. #209 defect 4 adds `refuted_remedy_cure_findings` (the pure DECISION half of turning a REFUTED `substance` remedy into WORK: one blocking-finding-shaped record per entry (per part, for a long marked list) that clears all seven gates -- REFUTED, a non-blank obligation and remedy, `remedy_type` resolving to `substance` rather than the advice-only `form`, an obligation matching a petition still OPEN on disk, no task already stamped `remedyFor` for it, and (PRD v0.28 requirement C.1/C.2, #276, task 005) `remedy_marker_fold` finding a case-insensitive `Done when:`/`Cured when:` marker in the remedy text with at most `_REMEDY_MAX_CLAUSES` (5) checkable clauses after it -- read by `LoopSupervisor._insert_refuted_remedy_tasks`, which turns each one into one cure task (a chain of them for a long marked list, below) through `state.insert_cure_tasks` and emits `PETITION_REMEDY_TASK_EVENT`; until then a `substance` remedy reached the plan nowhere, because the only thing it drove was moving the petitioned task to `failed`, whose sole legal successor is `skipped`). The marker is load-bearing for the SHAPE of what lands on the cure task, not only whether one is built at all: `remedy_marker_fold` splits the remedy at the marker into `(preamble, clauses)`, and the finding this function builds carries `evidence` from the preamble ALONE (plus the `(petition REFUTED for task <id>)` suffix when the obligation names a `failed` task) and `cured_when` from the clauses (PRD v0.43 A.6, #351: ONE parser, `petitions.parse_remedy_clauses`, decides what a clause is, and `transitions._remedy_item_errors`, this function and the cure criteria repair (`state._repair_cure_task_criteria`, which passes `plan_ingestion.repair_criteria(marked_lists=True)` for a remedy cure, a task carrying `remedyFor`) all ask it -- when every non-blank line after the marker opens with `<digits>.`, `<digits>)`, `-` or `*` plus whitespace and content, the text is a marked list with one clause per line, markers stripped, internal punctuation and order kept, and `cured_when` keeps the list's own lines, markers as written (blank lines dropped); a line that is a marker with no content is refused, among prose lines too; any other text uses the prose split `"; ".join`ed, unless that join would itself read as a marked item, when the prose is kept as written -- either way `cured_when` parses back to the same clauses, so the cure criteria repair reads it as the contract check did. Only remedy text is read this way: an ordinary review finding's `cured_when` keeps the prose bound `lint_proposal` holds a `successCriteria` to, in `transitions.review_cured_when_errors` and at its cure's repair alike) -- the marker's own bound already enforced the clause fits inside `cured_when`'s own bound, so nothing here folds or truncates it a second time. A remedy with no marker at all, an empty clause list, or more than `_REMEDY_MAX_CLAUSES` PROSE clauses after the marker clears none of the seven gates; a MARKED list past that bound clears them and yields one finding per part of at most `_REMEDY_MAX_CLAUSES` items (each carrying `chain_part`/`chain_parts`, PRD v0.43 A.6 requirement 3; engine-owned keys that `insert_cure_tasks` honours only on this `pass_kind="remedy"` insertion, never on a reviewer's or peer gate's finding), which `state.insert_cure_tasks` inserts atomically as consecutive cure tasks chained by `dependsOn` in list order -- each titled `(part i of n)`, keeping `remedyFor` and the petitioned task's phase, the petitioned task's dependents (that matched donor's alone, never a task the remedy prose names) re-pointed once onto the last part of its own chain, sweep and freeze edges attached to every part, and (on a phased plan) one lineage entry per donor phase. A remedy refused for any other reason produces no finding here; `transitions.review_remedy_errors` is the companion REFUSAL gate, wired into the review contract ladder exactly like `review_cured_when_errors` is for an overlong `cured_when`, so a worker-facing REFUTED `substance` remedy in either malformed shape is re-asked over by name rather than silently truncated into a `cured_when` built from the whole remedy text (the pre-#276 behaviour). `REMEDY_SHAPE_RULE` is that shape stated for the review hat, rendered by `petitions_review_context` and `LoopSupervisor._midrun_adjudication_extra` -- the two prompts built for a petition adjudication -- and `render_adjudication_only_blocks` (called by `LoopSupervisor.build_prompt` on every template) keeps `review.md`'s own adjudication-only block, delimited by `ADJUDICATION_ONLY_BEGIN`/`ADJUDICATION_ONLY_END`, only in a prompt whose extra block carries that rule, so a review prompt with no open petition states neither. |
| `src/ralphd/engine/run_record.py` | Task 006 (PRD requirement B.1, #140): builds and renders the run's own terminal record -- `build_run_record()` reads status.json (state/verdict/reason/approach/iterationsUsed/usage), the engine-owned per-approach judge verdicts in `approach-metadata.json` for both the live and every archived approach, falling back to the `approaches/NN/` findings sidecars only for an approach with no metadata entry (`build_approach_history`, task 035), `petition-adjudications.json` (`build_petitions_section`, via `petitions.read_adjudications` -- the RENDER read, which returns EVERY adjudicated entry, REFUTED with its remedy text included, and then merges the `petitions.PETITION_REFUTED_EVENT` witness log for a REFUTED adjudication that reached only that channel; `petitions.read_confirmed_adjudications` is the narrower EXEMPTION read behind `confirmed_obligations`, and the record renders more than it), every consumed steer (`build_steers_section`), every operator ruling under `<config_root>/amendments/` (`build_operator_rulings_section`), and every `notification.sent` event (`build_notifications_section`; a FAILED send emits the distinct `notification.failed` event instead -- task 009, requirement B.1 -- and never appears in this section). `render_run_record_markdown()` renders the identical record for a human -- every top-level section declared in `RECORD_SECTIONS` (plus, on a phased plan only, `PHASED_RECORD_SECTIONS`: the plan phases and a task listing with a phase column, v0.37), including `usage`'s per-direction token fields and its byPhase/byApproach/byTier breakdowns (task 035); `write_run_record()` writes both `artifacts/run-record.json` and `artifacts/run-record.md` and is called by `LoopSupervisor._write_run_record()` from `_finish()` (every entry to `finishing`) and from `_promote_finishing_state()`/`_promote_recorded_finishing_state()` (the later terminal transition that rewrites both). |
| `src/ralphd/engine/deferral_poll.py` | One `until.cmd` poll of a deferred task (#329): `/bin/sh -c cmd` as the agent uid, in the workspace, with the worker's scrubbed environment, in its own session, bounded to `min(pollEvery, 60 s)` with the whole process group killed past it; `PollRunner` is the seam the loop (and tests) call, and the output tail an event carries is redacted and at most 2 KB. |
| `src/ralphd/engine/resolver.py` | v0.41 B (§4.6): the dead-end resolver hat's pure half. `build_context` renders the prompt's `## Dead end` block (kind, tasks with criteria, dependencies, dependents, status history and every verify rejection reason, open petitions, numbering, budgets left) from the task table, event log, petitions and budgets alone; `parse_reply` checks a reply against the one resolver contract (exactly one of `plan_edit`, `petition`, `escalate`); `next_task_id` and the budget helpers are shared with the applier; `apply_plan_edit` / `lint_plan_edit` are the Decision 7 lint and the in-memory edit the applier writes in one `tasks.json` write (B.3) |
| `src/ralphd/prompts/resolver.md` | v0.41 B (§4.6): the `resolver` hat's prompt: the four dead-end kinds and the action that fits each, the four limits of a plan edit, the reply shape. Builtin-only (mount-overridable, not in `PROMPT_NAMES`) |
| `src/ralphd/engine/dead_end.py` | v0.41 A (§4.6): the dead-end vocabulary and its pure half. The four kinds (`unreachable`, `no_selectable`, `stagnation`, `validation_exhausted`), the `dead_end` setting's values and validation (`resolve` default, `pause`), the `deadEnd` status record, and the park question text; `LoopSupervisor._handle_dead_end` owns the effects |
| `src/ralphd/engine/contract_enforcement.py` | The re-prompt loop around `contracts.validate_payload` (task 010): malformed JSON, an absent payload, and valid JSON of the wrong shape are all ordinary cases here, re-prompted with the specific validation error up to `contract_retry_max` times, logged loudly to `events.jsonl`, and scored as one agent-fault iteration if the hat never recovers. |
| `src/ralphd/engine/plan_ingestion.py` | Ingests the planner's file-borne `plan-proposal.json` as untrusted input (task 011): schema validation, then semantic lint (unresolvable `dependsOn`, cycles, duplicate ids, boilerplate `successCriteria`, a task gated on this run's own terminal state), then apply — initialising every task to `pending` regardless of what the planner wrote for `status`. |
| `src/ralphd/engine/pre_review_gate.py` | v0.43 requirement A.3: the pure half of the pre-review gate -- the per-pass records kept in `status.json`'s `preReviewGate` (`register`: one `pending` record per granted cure pass of the final review, a phase review or the peer verdict gate, replacing an open one of the same scope; `pass_cure_task_ids`: the pass's own cure tasks out of what `state.insert_cure_tasks` returned, read from its lineage entry), the settlement test (`surviving_tasks`/`settled`: the pass's cure tasks that still stand and their replacements, `pass_lineage`: every task that replaces or is split from one of them, transitively, a cure any link of that lineage names in `supersedes` or a `skipped` one no longer counting, `validated` in vigilant mode and `completed` otherwise, a reopened sweep and a retake never waited for), the hold (`open_records`, `held_task_ids`: the pending tasks an open record keeps out of selection -- its `heldTaskIds` and every sweep) the redacted last-4,000-character output tail, and the repair task (`repair_task`, marked `gateRepairFor`; `review_section`, the `## Pre-review gate failed` text a confirmation review reads). The run itself -- the command through `deferral_poll.run_poll`, the clock bound, the abort race and the two events -- is `LoopSupervisor._run_pre_review_gate_if_due`. |
| `src/ralphd/engine/runner.py` | `AgentRunner` + `IterationResult`, and the one child-process path every runner shares: spawn, pump and scrub NDJSON into `output.jsonl`, parse events and usage, scan for the exact sentinels, enforce the iteration timeout and the startup-window watchdog, and kill the process group on every exit path. `PiRunner` spawns one `pi` process; `ClaudeCodeRunner` spawns the `claude-code` wrapper (`python -m ralphd.harness.claude_code`) in a per-call scratch area, links the skills into its config dir, and demuxes the wrapper's raw SDK envelopes into a scrubbed `<stem>.claude.jsonl`. `CodexRunner` is the runner registered for the `codex` harness (`LoopSupervisor._runners`); it takes the hat's tool names as `hat_tools`, never pi extensions, and never imports the Claude Agent SDK. Per call it makes `<stem>.codex-scratch/` with a fresh `codex-home/` (the wrapper's `CODEX_HOME`, holding only `config.toml`), the linked `skills/`, `wrapper.json` and `stderr.log`, spawns `python -m ralphd.harness.codex --config <scratch>/wrapper.json`, removes `codex-home/` and `skills/` in a `finally`, and demuxes the wrapper's raw Codex envelopes into a scrubbed `<stem>.codex.jsonl`. Its `_account_cost` prices each message from the run's `pricing` source: `costUSD` for a rate in the operator map, `costDerivedUSD` for one only a built-in table has, unpriced for no rate, with `costBasis` `metered`. |
| `src/ralphd/engine/llm_ping.py` | `ralphd-engine --llm-ping --harness H [--model M] [--timeout S]`, the far side of `ralphctl llm test` (§7.5): builds the runner an iteration on that harness uses (`PiRunner`, `ClaudeCodeRunner` or `CodexRunner`) over a scratch workspace, sends a one-line prompt, judges the `IterationResult` with `faults.explain_fault` and prints one scrubbed JSON verdict line. A non-zero exit with no error text of its own is reported as `the runner exited N: <tail>`, the tail being `runner_stderr_tail()`: the last 300 scrubbed characters of the child's stderr. It imports no SDK. |
| `src/ralphd/engine/privsep.py` | The uid boundary (§13.4): resolve the account iterations run as, drop the engine's *effective* identity to it while keeping root real and saved, and hand every spawn site the kwargs that drop a child all the way down. `separated()` reads the live process credentials, so nothing claims a boundary the kernel is not enforcing; every function is a no-op with one warning when the engine did not start as root. `root_for_write()`/`write_root_owned_json()` (task 105, #60 requirement D) reuse the same boundary the other direction: momentarily raise the engine's own effective uid back to root to write a file root-owned, restoring it before returning. `write_protected_tasks_json()`/`release_protected_tasks_dir()` (task 004, requirement B, #202) close the gap `write_root_owned_json()` left open for `tasks.json` specifically -- a root-owned FILE in an agent-writable DIRECTORY still lets a dropped child `os.replace()` a substituted document onto it, a directory-entry operation gated by the parent, never the target -- by landing the authoritative copy inside a root-owned 0700 directory (`PROTECTED_TASKS_DIRNAME`, self-healed against a precreated file or a planted symlink on every write, not only at creation) and refreshing an ordinary agent-readable view copy alongside it; the protected directory is handed back to the agent uid at the engine's own shutdown funnel so a host-side `rm`/`DELETE` can still remove it. |
| `src/ralphd/engine/api.py` | The FastAPI app: every route in §3.1, bearer-token enforcement, the SSE event stream, `GET /logs` tail and live-follow on top of `log_merge`, `PATCH /config/budget`, and the config CRUD that writes into the overlay and re-places creds/skills immediately. |
| `src/ralphd/engine/faults.py` | `classify_fault()` — a pure function mapping a finished iteration to `"infra"`, `"work"`, `"signal"`, `"rate_limit"`, `"refused"` or `None` (§8.2), with `INFRA_SIGNATURES` and `REFUSED_SIGNATURES` as the two reviewable signature tables (one row per pattern, labelled by family) and the `aborted`/operator carve-out. No engine state. |
| `src/ralphd/engine/pricing.py` | `PricingMap`: the optional host-side per-million-token rate table with gateway alias globs and declared-free patterns, used *only* when the provider quoted no usable price, producing a cost marked derived and never merged into `costUSD`. `PricingChain` layers the operator map over a built-in table so exactly one of them prices any message, and `resolve_pricing()` builds whichever of the two `price_strategy` asks for (§8.6). |
| `src/ralphd/engine/spend_caps.py` | Spend caps (#321, §6.2 `spend_caps`): the valid keys (`MODEL_HATS`, `total` and a provider name) and levels (`overall`, `per_approach`), validation of a block or a `HAT=USD` flag, `resolve()` (registry < template < flag, per hat and per level, each entry stamped with its source), `normalize_recorded()` (the engine's read of `job.yaml`) and the unpriceable check `ralphctl start` runs before any run directory exists. |
| `src/ralphd/engine/pricing_aws.py` | The shipped AWS Bedrock rate table: canonical per-model USD/Mtok rates, a generated alias map for the gateway spellings, and a machine-readable `AS_OF` date with a `staleness()` verdict. Exposed as a `PricingMap` through `pricing_map()`, so there is one matcher rather than a second resolver, and refreshed by `tools/refresh_bedrock_rates.py`. |
| `src/ralphd/engine/providers.py` | The provider declarations of an LLM profile's `pi.providers.<name>` block (E.3): `resolve_declarations` validates `wire`, `base_url_env` and `token_env` (valid as a whole string, distinct, non-reserved variable names) and removes them from the pi fragment; `read_declarations` loads the `providers` object of `llm-wiring.json`; `declared_wire`, `declared_env_names` and `other_token_names` answer for one ref. Names only, never a value. |
| `src/ralphd/engine/redact.py` | The mechanical secret scrubber: build the value set from env vars and placed cred files, rebuild it after any creds/llm mutation, keep it in memory only, and expose `scrub_text` to the three write/serve points. `scrub_text` and the `codex` wrapper's mask share `mask_values`, which masks a value however JSON escaping spells it, at any nesting depth (§13.1). Enforces the ≥8-character floor. |
| `src/ralphd/harness/__init__.py` | The package for agent harnesses other than pi; docstring only. |
| `src/ralphd/harness/normalise.py` | The pure SDK-message to pi-event normaliser. `Normaliser(model_ref=...)` takes plain dicts (`dataclasses.asdict` of an SDK message, tagged with a `kind` of `assistant`, `user`, `result` or `rate_limit`) through `feed` and returns pi-shaped events: `message_start`, `message_update` (`text_delta`/`text_end`, `thinking_start`/`thinking_delta`), exactly one `tool_execution_start` per tool call, `tool_execution_end`, and one `message_end` per assistant message id with `usage` counted once per id (`input`, `output`, `cacheRead`, `cacheWrite`, `totalTokens` as their sum), `provider: "anthropic"` and the SDK model id. SDK tool names map to pi names (`Read` to `read`, `mcp__ralphd__X` to `X`) and `file_path` maps to `path`. A final `result` text that differs from the last assistant text is emitted as a trailing assistant `message_end`, so `final_text` and `saw_complete` read the promise line. `finish(error)` emits an in-band `message_end` with `stopReason: "error"` and an `errorMessage` of `<status> <type>: <message>`, plus `ralphd: {httpStatus, errorType}` hints for humans. It imports no SDK and does no I/O, so the engine process can import it. |
| `src/ralphd/harness/skills_index.py` | `skills_index(skills)`: the text index of the effective skills both wrappers hand the model (the `claude-code` wrapper in its system prompt, the `codex` wrapper in front of the prompt). SDK-free; `claude_code.py` re-exports it. |
| `src/ralphd/harness/codex.py` | The SDK-free helpers of the `codex` harness; it never imports `claude_agent_sdk` or `ralphd.harness.claude_code`. `CODEX_EFFORT_TABLE` maps a hat's level to `model_reasoning_effort`: `off`, `minimal` and `low` to `low`, `medium` to `medium`, `high` and `xhigh` to `high`; `effort_options(thinking, effort)` returns that value (thinking wins) and falls back to `medium` for an unset or unmapped level. Only `low`, `medium` and `high` are ever sent, and the tier step-down works on the table unchanged. A codex hat bills `metered` (`JobConfig.billing_for`); `HARNESS_REFUSED_BASES` refuses `subscription` for it. The module is also the `codex` wrapper (`python -m ralphd.harness.codex --config <scratch>/wrapper.json`, run by `CodexRunner`): it writes `config.toml` into the scratch `CODEX_HOME` (never an `AGENTS.md`) and runs `codex exec --json --skip-git-repo-check --ephemeral -C <workspace> --dangerously-bypass-approvals-and-sandbox -` in its own process group, with the hat-tool line (only when the hat has tools), the skills index and the prompt on stdin and no prompt argument. `config.toml` carries `model` (the ref without its provider prefix, so `aigw-openai/openai.gpt-6.1-sol` gives `openai.gpt-6.1-sol`), `model_provider = "aigw"`, `service_tier = "auto"`, `model_reasoning_effort`, `web_search = "disabled"`, `project_doc_max_bytes = 0`, `skills.bundled.enabled = false`, `skills.include_instructions = false`, `features.multi_agent`, `features.goals` and `features.view_image` all `false`, `[mcp_servers.ralphd]` only when the hat has tools (the stdio relay `ralphd.harness.codex_mcp`), and `[model_providers.aigw]` with `name`, `base_url` (`AIGW_OPENAI_BASE_URL`, or the provider's declared `base_url_env`), `env_key = "AWS_BEARER_TOKEN_BEDROCK"` (or the provider's declared `token_env`), `wire_api = "responses"`, `request_max_retries` and `stream_max_retries` both 2, and `env_http_headers` naming, for each header pi's `models.json` holds for the model's provider (the profile's and `--llm-header` ones), the environment variable (`RALPHD_CODEX_HEADER_<n>`) that carries its value. The bearer token reaches `codex` only through its `env_key` variable and each header value only through its own variable: no config, argv or wrapper file holds either value, whether the header value is a literal or was resolved from a `${env:}`, `${file:}` or `${cmd:}` reference, and the wrapper and runner mask header values of at least `MIN_SECRET_LEN` (8) characters as `[REDACTED:codex-header:<name>]` in every stream they keep. Both the wrapper and `scrub_text` mask through the one routine `redact.mask_values`, so a credential with a quote, a backslash, a control or a non-ASCII character cannot be recovered by decoding `output.jsonl`, `output.codex.jsonl`, `stderr.log`, the rendered log or `final_text`, at any JSON nesting depth or as a bare escaped string body (§13.1). `CodexRunner` passes the reply's `final_text` through `scrub_text` with the live redaction map and the header values before the engine reads it, so a redaction-map secret the wrapper does not know is masked there as well. The wrapper first scrubs its own environment (`scrub_environ`): `OPENAI_API_KEY`, `CODEX_API_KEY`, `OPENAI_BASE_URL`, every `CODEX_*` and `OPENAI_*` variable, and the claude-code gateway routing (`ANTHROPIC_*` credentials and routing, `CLAUDE_CODE_*`, `CLAUDE_CONFIG_DIR`, `CLAUDECODE`, `CLAUDE_EFFORT`, `CLAUDE_PID`) never reach `codex`, which sees `AWS_BEARER_TOKEN_BEDROCK`, `AIGW_OPENAI_BASE_URL` (or, on a provider that declares them, only the declared variables, which `scrub_environ` keeps whatever their names) and the `CODEX_HOME` it sets itself. `CodexRunner` writes the declared names into `wrapper.json` (`base_url_env`, `token_env`, names only), applies the same strip (`strip_for_codex`) to the wrapper's own environment before spawning it, so the wrapper process never holds `CLAUDE_CODE_OAUTH_TOKEN` either, and removes every token another provider declares from the child's environment; `PiRunner` does the same for a pi child, and `ClaudeCodeRunner` removes every declared token and `AWS_BEARER_TOKEN_BEDROCK` from its child's; both scrub the declared token values from what they keep, and `redact.build_redaction_map` takes a declared token variable as a candidate whatever its name. Before a turn it runs `<cli> --version` (`$RALPHD_CODEX_CLI_PATH`, else `codex` on `PATH`) and compares it to `CODEX_MIN_VERSION` with the shared `ralphd.cli.versions.compare_versions`: below it, or output present with no version in it, the wrapper ends in-band with `codex_version_too_old`, and with no binary `codex_cli_not_found` (`codex-version` and `codex-cli-missing` refusals, §8.3); a probe that times out (`PROBE_TIMEOUT_S`, 30 s) or cannot be run although the file exists ends with `codex_version_probe_failed`, and one that printed nothing with `codex_version_probe_empty`, both transient infra faults (§8.3), never "too old" (the three probe outcomes are described in §8.3). With `AIGW_OPENAI_BASE_URL` or `AWS_BEARER_TOKEN_BEDROCK` (or the declared `base_url_env` / `token_env`) absent the wrapper does not start `codex` and ends in-band with a `message_end` of `stopReason` `error` whose `errorMessage` begins `codex_gateway_not_configured` and names the missing variable; `faults.py` classifies it as the `codex-gateway` refusal family (§8.3). The wrapper masks the token's value in every line it prints and in each line of `codex`'s stderr, which leaves the wrapper as a `ralphd.codex_stderr` envelope on stdout; the engine's `scrub_text` (the live redaction map, so every redaction-map value and not only the token) masks the stdout lines, `output.jsonl` and `output.codex.jsonl`, and writes every stderr line to `stderr.log` through the same call. The wrapper never opens `stderr.log`: its own Python-level stderr (a traceback, a warning) leaves as `ralphd.codex_stderr` envelopes too, and whatever its process writes straight to fd 2 reaches `CodexRunner` on the merged pipe as a line that is not a JSON object, which also goes to `stderr.log` through `scrub_text`. `CodexRunner` is the file's only writer, so every line is masked before it reaches disk. On SIGINT the wrapper signals the `codex` group, ends the stream with a `stopReason` `aborted` `message_end` and exits 130 (SIGKILL on the group after `INTERRUPT_GRACE_S`); success is `turn.completed` and exit 0, and an exit without a terminal event is an error result, and a codex hat is priced from the run's `pricing` source with `costBasis` `metered` (§8.6). |
| `src/ralphd/harness/codex_mcp.py` | The stdio MCP relay that serves a `codex` hat's tools (`python -m ralphd.harness.codex_mcp --tools <names>`), started by `codex` as the `ralphd` MCP server. It speaks newline-delimited JSON-RPC and answers `initialize`, `ping`, `tools/list` and `tools/call`: `tools/list` advertises `hat_tools.sdk_tool_specs` (the same names, descriptions and JSON Schemas the `claude-code` SDK server advertises) and `tools/call` relays through `hat_tools.call` with the run root from `RALPHD_HAT_TOOLS_RUN`, returning the broker's response JSON as one text content block, never flagged as an error. The `codex` wrapper writes it into `config.toml` as `[mcp_servers.ralphd]` (`command`, `args`, `tool_timeout_sec`, and an `env` table naming the run root) only when the hat has tools, and puts a line at the head of the prompt saying the hat's tools are `ralphd` namespace tools; a hat with none gets no `mcp_servers` table. The module imports no `claude_agent_sdk` and no `ralphd.engine` module other than `hat_tools`. The `ralphd` tool items normalise to the bare tool name. |
| `src/ralphd/harness/codex_normalise.py` | The pure Codex-event to pi-event normaliser; it imports no SDK and does no I/O. `CodexNormaliser(model_ref=...)` takes decoded `codex exec --json` events through `feed` and returns pi events: `thread.started` and `turn.started` give none; a `reasoning` item gives `thinking_start` and `thinking_delta`; an `agent_message` gives `text_delta` and `text_end`; a `command_execution` gives `tool_execution_start` (`bash`, `args.command`) and `tool_execution_end` (`isError` when `exit_code` is non-zero, `result` the aggregated output); a `file_change` gives one `write` (kind `add`) or `edit` pair per change with `path` and `kind`; an `mcp_tool_call` on server `ralphd` gives a pair with the bare tool name; `turn.completed` gives `message_end` and `turn.failed` an error `message_end`. Codex has no message ids: a reasoning or agent message that follows a tool item starts a new assistant message, a group holding a tool call ends `toolUse` and one without ends `stop`, `provider` is `openai` and `model` is the model ref (`state.model_ids` resolves it). An unknown event or item type, and an `error` event, give no pi event and are not stall traffic (`is_traffic`). Usage maps as `input` = `input_tokens - cached_input_tokens - cache_write_input_tokens`, `cacheRead` = `cached_input_tokens`, `cacheWrite` = `cache_write_input_tokens`, `output` = `output_tokens`, `totalTokens` = `input_tokens + output_tokens`, a missing field counting as 0; Codex's `usage` is cumulative for the thread, so each `message_end` carries the delta from the previous `turn.completed`, and no `cost` block (the engine prices the tokens). `turn.failed` gives `stopReason` `error` with the message as `errorMessage` and `ralphd.httpStatus` when a status code is parseable from it (absent otherwise); a message naming `max_output_tokens` gives `length` and keeps the partial text, so a text-free one classifies `output_truncated`; a `Reconnecting... n/5` `error` event is non-terminal. Tolerance rule: an unknown event or item type gives no pi event, no exception and no stall-resetting traffic, and a stream with no terminal event is closed by `finish(error)` as a `stopReason` `error` message. |
| `src/ralphd/harness/claude_code.py` | The `claude-code` harness wrapper, run as a child process and the only module that imports `claude_agent_sdk`: scrubs its own env (credentials, `CLAUDE_CODE_*` and gateway/cloud routing, §6.5), refuses a CLI below `CLAUDE_CODE_MIN_VERSION` (compared with the shared `ralphd.cli.versions.compare_versions`; a `-v` probe that times out or cannot be run ends in-band with the transient `claude_code_version_probe_failed`, and one that prints nothing with the transient `claude_code_version_probe_empty`, never "too old", §8.3), calls the SDK's `query()` with an isolated Claude Code (fresh config dir and home, no setting sources, `skills=[]`, no persisted session, `bypassPermissions`, exactly the six built-in tools, `EFFORT_TABLE`), and prints a raw envelope plus the normalised pi events for every SDK message. `--probe-version` prints the SDK and CLI versions. |
| `src/ralphd/engine/commit_scan.py` | Task 029 (PRD v0.25 requirement I.2, #210): the git sink's bound. `redact.py` scrubs known secret VALUES out of everything the engine persists or serves; a commit the worker writes and pushes is neither, and that sink is irrevocable. `scan_commits_for_secrets` is the detector — VALUE matching only against the redaction map's `value -> label` pairs, never a "looks like a token" shape, over every commit in a boundary range's MESSAGE and then DIFF. `push_if_clean` is the engine-side gate (scan first; a `git push` subprocess starts only on a clean scan), `install_push_gate`/`gate_push_refs`/`hook_main` are the same scan reached from git's OWN `pre-push` hook through an engine-owned `core.hooksPath` outside the workspace — the layer that stops the WORKER's own mid-iteration push, which the task boundary is too late to prevent — and `refusal_text` is the one refusal spelling, naming the variable NAME only and never the matched value. `LoopSupervisor._scan_task_boundary_commits`/`_install_commit_scan_push_gate` are the production call sites; fails open on an unreadable git read, like its `loop.py` siblings. |
| `src/ralphd/engine/creds.py` | `place_creds()`: `/config/creds` (plus overlay and tombstones) → `~/.creds/*.env` and `*.vars` at `0600`, conventional extras (`gitconfig`, `git-credentials`, `netrc`, `ssh/`), and the one-shot `setup.sh` escape hatch. Logs names, never contents. |
| `src/ralphd/engine/skills.py` | `place_skills()`: rebuild `~/.pi/agent/skills/` from scratch (symlinks) out of mounted skills, API-origin overlay skills that win over same-named mounted ones, and tombstones — cheap enough to re-run after every mutation, so skill CRUD needs no restart. `link_skills()` links the same sources into a `claude-code` iteration's config dir, and `verify_placement()` checks both roots. |
| `src/ralphd/engine/llm.py` | The mid-run LLM path: `PUT /config/llm` writes the env-override set to the overlay (read fresh each iteration) and deep-merges a `models.json` fragment into the file `pi` itself reads, so a rotated key applies to the next invocation. `provider_keys()`/`check_hat_routes()` (§3.1) take `home` as a required keyword-only argument — no ambient `$HOME` fallback — so a caller that omits it gets a `TypeError` before either ever reads a filesystem path. |
| `src/ralphd/cli/main.py` | `ralphctl`: every subcommand, the `docker run` assembly for `start`/`resume`, the registry and its defaults, templates, run-id generation, the API client, `--json` output and exit codes, `logs`/`watch` streaming and `tail`-style argv preprocessing, `doctor`/`doctor --fix`/`repair`, the auto-resume opt-in and its crash-loop guard, and `AUTO_RESUME_DEFAULT` as the single default literal. |
| `src/ralphd/cli/callbacks_store.py` | The callbacks directory (§3.3): its registration, run and inbox files with their schema and atomic replacement, the registry lock (the only way to write a registration or run file), the launch lock per run, the inbox lock and the bounded log. |
| `src/ralphd/cli/log_render.py` | The shared NDJSON→lines pretty renderer: iteration/phase headers, streamed assistant text, tool calls as one-liners, thinking collapsed to a single marker per block, per-iteration usage/cost footers, errors highlighted. `tty=False` yields plain text with no ANSI and no `\r`. Lives here, not in `main.py`, because the hub must import it without a cycle. |
| `src/ralphd/cli/image.py` | The job image, declaratively and docker-free: which files are inputs (`IMAGE_INPUTS`), how they hash to a tag, the packaged-inputs fallback for an install with no checkout (`PACKAGED_FILES`), and the text of the generated derived recipe (§3.2). Runs no builds — `cli/main.py` does that. |
| `src/ralphd/cli/patch.py` | Reading a reflect phase's `suggestions.diff` (§16): parse a unified diff, select a subset of its files up front (`select_patches`, §17 entry 2), plan it against a target tree (which paths it would touch, the new content, one structured rejection per hunk that does not fit — naming the file and the `@@` header), and write only under a separate `apply_plan()` call, all-or-nothing. No `git`/`patch` subprocess, no fuzzy matching, no renames: a diff this cannot apply is refused, never guessed at. Prints nothing and reads no run directory — `cli/main.py` owns the verb. |
| `src/ralphd/cli/versions.py` | The one dotted-version helper (`parse_version`, `compare_versions`; a malformed version parses to `None` and compares as unknown). Pure and stdlib-only; `cli/ui_server.py` uses it for the run payload's `undeferAvailable` and the missing-undefer-route message (§11.3), and the `claude-code` and `codex` wrappers' version gates compare the CLI version to their minimum with `compare_versions` (each only extracts the dotted version from its CLI's output). |
| `src/ralphd/cli/callbacks_reader.py` | Reading a run's record for callbacks (§3.3): the table of wake-ups, positions and launch endings, event ids and the checks on what is handed out. |
| `src/ralphd/cli/ui_server.py` | The hub server: `/api/runs` and `/api/runs/<id>[/logs,/prd,/steering,/documents,/artifacts,/fault,/cost,/iterations/<n>,/steer,/retry,/unpause,/tasks/<task>/undefer]` over the registry (`DELETE /api/runs/<id>` for a terminal run), proxying a run's live API with a short timeout and falling back to the run dir (`"live": false`) rather than 500-ing on the four views that have a live answer at all; renders log tails, cost breakdowns, fault explanations and iteration detail through the same modules `ralphctl` prints, server-side, so the browser only displays strings; serves the static bundle with `index.html` fallback. Task 013: `rendered_log_lines`'s tail request tries `render_index.bounded_tail` first, on both its live and dead-run surfaces alike (reading the run directory directly serves either identically) — `bounded_tail` walks backward across however many earlier iterations still carry a usable render index when the requested line count exceeds the latest iteration's own rendered output, so only when no usable index covers the request (no iteration yet, or an iteration the walk still needs has no usable index) does the older, growth-based outer fetch (`_fetch_live_tail`/`_fetch_dead_tail`) run at all. Task 014: when that render index is unusable (genuinely absent, truncated, or version/size-mismatched) so this outer fetch is the one answering, it no longer accepts a fetch merely because it already rendered enough lines — if the raw text's own `collapseSeed` still discloses an `unresolved` flag (`log_merge`'s own guess, never a measurement), the loop keeps doubling its bound and re-fetching, paying whatever scan the transcript demands, until either the flag resolves or there is provably no more of this iteration left to read (`content_lines < bound`). A guessed flag is never rendered as if it were certain, and an already-streamed suffix is never replayed in its place. The byte bound is a property of the indexed read only: a cold read with no usable index is a correctness scan with no byte bound, and can read the whole latest-iteration transcript. Task 015 (v0.26 requirement C.4, #271/#272): the absent-index cost above is paid at most once per iteration -- originally scoped to the LATEST iteration alone. `_ABSENT_INDEX_CACHE` (module-level, `{run_id: {iteration number: ((inode, size, mtime_ns, ctime_ns), index)}}`, the same per-run-id shape/LRU discipline `_bound_run_cache` already applies to `_LOG_TAIL_CACHE`/`_ITERATION_ROW_CACHE`/etc., capped and dropped by `_drop_run_detail_caches` on `delete_run`) is a HUB-owned cache, never written into any run dir the hub only reads: it holds, per run id, one entry PER ITERATION NUMBER, so a tail spanning several unindexed/unusably-indexed cold iterations caches each of their scans independently rather than sharing one slot the newest iteration's own scan would otherwise evict. Task cure-01-02-2 (v0.26 requirement C.4, D.1; DoD 3) re-keys each entry's own identity witness from a size-only pair to the full `(inode, size, mtime_ns)` triple `render_index` itself already uses -- a size-only key let two DIFFERENT runs' same-numbered iterations collide whenever their transcripts happened to share a byte count, a correctness gap size alone could not close; the finer witness also means a live iteration's in-place, same-size rewrite (whose mtime moves even though neither its inode nor its size do) is caught exactly as `render_index`'s own witness already catches it. Task cure-01-03-2 (v0.26 requirement C.1/C.3, D.1; DoD 3) extends that triple to a quadruple by adding `ctime_ns`: an ordinary, timestamp-preserving rewrite that restores the transcript's original mtime via `os.utime` afterwards leaves the triple unchanged, but always moves ctime (a normal write cannot restore it the way it can mtime), so both the cache's own lookup and `render_index.bounded_tail(..., index=)`'s witness check on an already-cached index now catch it too. `_absent_index_cache_get`/`_absent_index_cache_put` are the read/write sides (`compute_render_index`, never `write_index`, so the run dir is never touched); `_absent_index_cache_lookup_or_rebuild_refused(run_root, run_id)` builds `bounded_tail`'s new `on_missing=` callback (`render_index.py`, above) for `rendered_log_lines`'s FIRST, always-attempted pass: a hit in the per-iteration cache is reused outright, an iteration with an on-disk `render_index.json` that exists but was refused is rebuilt from the transcript's current bytes right here and cached (folding in task cure-01-01-4's own single-iteration `_refused_index_rebuild`, now retired), and an iteration with neither -- but this SAME run already has at least one OTHER iteration number cached and still valid for its current on-disk identity -- is rebuilt eagerly too (task cure-01-02-3, v0.26 requirement C.4, D.1; DoD 3, review-135): declining here would make `bounded_tail` abandon the WHOLE walk and fall through to the growth-based fetch below, which reads every iteration the tail needs straight off disk with no cache of its own, rescanning that OTHER, genuinely unchanged iteration's full bytes purely because THIS one changed -- exactly the falsifying case a review caught (a two-cold-iteration tail, only the newer one appended to or rewritten, still re-read the older, unchanged one's ~11.8M bytes). An iteration with neither an on-disk index nor ANY other iteration of this run cached and valid declines (`None`) exactly as an absent index always has, falling through to the growth-based fetch below -- so a lone or still-growing absent-index iteration with nothing else of its run cached yet never pays a from-scratch rebuild on every single poll merely because its own size changed again; only a run that already has another settled iteration's cache worth protecting pays the eager rebuild instead. Deliberately never keyed off the mere PRESENCE of a same-numbered cache entry regardless of whether it still matches, since this cache is shared, by run id and iteration number alone, across every run this hub process ever serves, and a bare stale entry left behind by an unrelated earlier run reusing the same id and number would otherwise force a needless eager rebuild -- the OTHER-iteration check above always re-validates through `_absent_index_cache_get`'s own identity check against THIS run's iterations, never a bare presence test. Once that first attempt fails and the older growth-based fetch (`_fetch_live_tail`/`_fetch_dead_tail`) has resolved the tail some other way, `_absent_index_cache_fill(run_root, run_id, n, force=grew)` walks `bounded_tail`'s backward walk a second time with an `on_missing` that builds and caches (`_absent_index_cache_put`) every iteration still found missing or unusable -- not merely the latest one (task 015's own original scope) -- so a LATER repeated tail spanning the SAME cold iterations is served entirely by the first, lookup-only pass, never rescanning any of them again. `force` (task cure-01-04, v0.26 requirement C.4, DoD 3; unchanged by this task) is the caller's own report of whether ITS scan actually needed the growth-based fetch's own FULL-ask bound to resolve (both fetch functions' own third return value); an iteration is skipped (a silent no-op, no cache write) only when `force` is false AND that iteration's own legacy `collapse_index.json` is present and valid -- PRD P's own cheap, collapse-index-bounded fixtures resolve within a couple of growth rounds without ever reading their iteration's own transcript in full, so building a whole extra render index for one here would be a NEW cost this task must not add. Any transcript growth, in-place rewrite or replacement at all changes an iteration's own identity and the next request against it scans (and recaches) again, so staleness only ever costs a repeat of that ONE iteration's own scan, never a wrong render and never every other iteration's own already-cached coverage. |
| `src/ralphd/cli/llm_profiles.py` | Named-profile loading and host-side resolution: `${env:}`/`${file:}`/`${cmd:}` references evaluated exactly once, before the container starts, into `env`/`mounts`/`pi`. The `host` and `none` built-ins never reach this module. `MASK` is what `llm show` prints instead of a value. |
| `src/ralphd/cli/web/index.html` | The hub shell — one page, no framework, no build step. |
| `src/ralphd/cli/web/app.js` | Hub behaviour: run list with client-side sorting whose state lives outside the DOM (the table is rebuilt every few seconds), run detail with task table, iteration timeline, log tail, steering form and history, state-document/artifact/fault/cost/iteration dialogs, the delete affordance, degraded card with countdown and retry-now. Agent-authored text is rendered with `textContent` only, never `innerHTML`. D.2 (v0.43): the task table has a tier column between status and title (a pill: the effective tier, `baseline → effective` when they differ, a `ladder spent` marker with an explanatory title when `tierLadderExhausted`, `normal` when the task has no `tier`); every word is the server's (`engine.state.format_task_tier`, attached as the payload's `taskTierDisplay` map, `{task id: wording}`, by `ui_server._with_task_tier_display`, also for an archived approach) and the page only places text nodes. Under 700px the column hides and the same nodes show inside the status cell, so the table gains no horizontal scroll; the task dialog lists the baseline tier, the effective tier and the exhausted flag. |
| `src/ralphd/cli/web/style.css` | Hub styling, including the warning/degraded/snapshot treatments the JS keys off. |
| `src/ralphd/testing/__init__.py` | The test doubles that ship with the package (`mockagent`, `mockmodel` and the scenario directory they share); docstring only. |
| `src/ralphd/testing/mockagent/__init__.py` | The scripted agent's package marker. |
| `src/ralphd/testing/mockagent/__main__.py` | `python -m ralphd.testing.mockagent`: picks the front-end, runs one invocation, and carries the `list`, `path` and `launchers` subcommands. |
| `src/ralphd/testing/mockagent/core.py` | One invocation's context: the prompt, the hat it names, the visit count and the `{run_id}`/`{task_id}`/`{visit}`/`{phase}` substitution. |
| `src/ralphd/testing/mockagent/dsl.py` | The scenario DSL parser, the eight step kinds and the shared scenario directory. |
| `src/ralphd/testing/mockagent/hats.py` | Which of the nine hats a prompt addresses and the contract payload each hat's `claim` produces. |
| `src/ralphd/testing/mockagent/steps.py` | Runs a scenario's steps through a front-end's emitter. |
| `src/ralphd/testing/mockagent/observe.py` | The observation log: invocation, measured exec and answer lines, and `read`. |
| `src/ralphd/testing/mockagent/exechook/sitecustomize.py` | The start-up hook mockagent puts on its children's `PYTHONPATH` so each Python program started below an invocation logs itself. |
| `src/ralphd/testing/mockagent/frontends/__init__.py` | The three front-end names and the argv detector. |
| `src/ralphd/testing/mockagent/frontends/pi.py` | The `pi -p --mode json` NDJSON front-end. |
| `src/ralphd/testing/mockagent/frontends/claude.py` | The Claude Code stream-json front-end. |
| `src/ralphd/testing/mockagent/frontends/codex.py` | The `codex exec --json` NDJSON front-end. |
| `src/ralphd/testing/mockagent/frontends/legacy.py` | The `legacy` front-end: serves a scenario carrying `legacy: {frontend, env}` with the scripted behaviour of the former stub programs, with the `STUB_*` variables dropped and the scenario's `env` put back. |
| `src/ralphd/testing/mockagent/legacy/__init__.py` | The package marker of the former stub programs' scripted behaviours. |
| `src/ralphd/testing/mockagent/legacy/pi.py` | The scripted behaviour of the former `tests/stub-pi/pi`, run by the `legacy` front-end. |
| `src/ralphd/testing/mockagent/legacy/claude.py` | The scripted behaviour of the former `tests/stub-claude/claude`, run by the `legacy` front-end. |
| `src/ralphd/testing/mockagent/legacy/codex.py` | The scripted behaviour of the former `tests/stub-codex/codex`, run by the `legacy` front-end. |
| `src/ralphd/testing/mockmodel/__init__.py` | The scripted model endpoint's package marker. |
| `src/ralphd/testing/mockmodel/__main__.py` | `python -m ralphd.testing.mockmodel serve`: binds loopback, prints its address, queues `--fault`s; also `list` and `path`. |
| `src/ralphd/testing/mockmodel/server.py` | The HTTP server: the OpenAI responses, Anthropic messages and Bedrock runtime routes, the fault queue (429, 5xx, truncated, slow) and the request log. |
| `src/ralphd/testing/mockmodel/shapes.py` | The three wire shapes as pure functions of an answer, SSE and AWS event-stream framing, and the event-stream decoder. |
| `src/ralphd/testing/mockmodel/answers.py` | The scenario's answer for the hat a request addresses: reasoning, reply text, usage or a deliberate failure. |
| `src/ralphd/testing/l2/__init__.py` | The L2 harness's package marker and its public names. |
| `src/ralphd/testing/l2/__main__.py` | `python -m ralphd.testing.l2 reap`: removes one attempt's labelled objects, or the stale ones a dead session left. |
| `src/ralphd/testing/l2/docker.py` | The `docker` CLI wrapper: one endpoint per call, the injectable runner and the label names; every command and error passes through the placement's redaction. |
| `src/ralphd/testing/l2/placement.py` | `Placement`: endpoints, roles, reach and the optional registry, loaded from the file `RALPHD_L2_PLACEMENT` names (local-only by default), and the redaction of hosts to placement keys. |
| `src/ralphd/testing/l2/records.py` | The harness's JSON-lines records and its `ralphd.l2` log line, scrubbed to placement keys. |
| `src/ralphd/testing/l2/images.py` | `ImageSet`: build contexts hashed over their files and the base image's digest, and the platform-aware `ensure` (local, pull, or build). |
| `src/ralphd/testing/l2/stack.py` | `Stack`: the labelled network, volumes and containers of one attempt, teardown by recorded id then by label, and the session-start reap of dead attempts. |
| `src/ralphd/testing/l2/scenario.py` | `Scenario`: one test's run id, label namespace, job repo and deadline on the shared stack, its own route to the controller, and `Run`, the result read back through the controller. |
| `src/ralphd/testing/l2/faultproxy.py` | The TCP fault proxy that runs in the L2 CLI container: one named route per scenario, each with its own mode (pass, drop, stall, blackhole), so a fault reaches one scenario's client only. |
| `src/ralphd/testing/l2/images/l2client.py` | The client that runs in the L2 CLI container: waits for workers, adds labels, submits a job and reads the controller. |
| `src/ralphd/testing/l2/control/__init__.py` | The L2 controller and worker package marker (copied into the role images as `l2control`). |
| `src/ralphd/testing/l2/control/common.py` | Listen-address and ready-file helpers shared by the L2 controller and worker. |
| `src/ralphd/testing/l2/control/controller.py` | The L2 controller: client HTTP API, the worker websocket, the catalogue and label-aware dispatch. |
| `src/ralphd/testing/l2/control/worker.py` | The L2 worker: dials the controller, launches a real `ralphd-engine` per assignment and ships its events. |
| `src/ralphd/testing/l2/control/l2engine.py` | The worker-side launch of `ralphd-engine` for an assignment (config dir, workspace clone, agent first on `PATH`) and the deadline kill. |
| `src/ralphd/testing/l2/control/locks.py` | The L2 worker's run-directory lock and engine-identity check. |
| `src/ralphd/testing/l2/control/secrets.py` | The L2 controller and worker's secret-envelope helpers. |
| `src/ralphd/testing/l2/control/transport.py` | Sequenced event buffer, command log and reconnect delays for the controller-worker link. |
| `src/ralphd/{cli,engine}/__init__.py` | Empty package markers. |
## 4. The loop

One job is one loop, supervised by `LoopSupervisor` in
`src/ralphd/engine/loop.py`: which phase runs next, on which model, whether an
attempt cost the job an iteration, when an approach is abandoned, when the run
goes terminal. The agent is stateless across iterations — each one is a fresh `pi`
subprocess (`src/ralphd/engine/runner.py`) fed a prompt on stdin, whose only
memory of the run is what earlier iterations wrote to the run directory and the
workspace.

**The loop never trusts a claim it can check.** A worker's "done" is a sentinel
string that buys an independent review; a review's verdict is the only thing that
can make a run succeed.

### 4.1 Phases

An iteration runs exactly one phase. There are five.

| phase | prompt | given | must produce |
|---|---|---|---|
| `planning` | `planning.md` | PRD, workspace | a file-borne `plan-proposal.json` plus `{"proposal_path": ..., "summary": ..., "standing_rules": ...}` (task 120/107) -- the harness ingests the proposal into `tasks.json`, initialising every task to `pending`, and pins `standing_rules` (when supplied) as this run's own `standing-rules.md`, re-injected into `notes.md`'s `## Standing rules` block after every later iteration (§5.1) |
| `worker` | `worker.md` | `tasks.json`, `notes.md`, workspace | `{"verdict": "complete", "task_id": ...}` for the task the harness assigned this iteration (task 116) -- `{"verdict": "complete"}` alone is refused; a `no_verdict`/`unsatisfiable` verdict, or nothing parseable, leaves the task's status untouched -- the harness alone applies the resulting move (`awaiting-validation`/`completed`), never the agent's own `tasks.json` write; `notes.md` refreshed; the narrower whole-plan `{"verdict": "plan_complete"}` (v0.14 requirement O, #100, task 015 -- retiring the `<promise>COMPLETE</promise>` marker) only when no task was assigned this iteration and every task the plan holds was ALREADY `completed`/`validated`/`skipped` before it started, apart from the statuses that do not refuse the claim: `awaiting-validation` (not terminal, not done, never blocks) and a `superseded` forced-split parent (terminal, not done, never blocks) -- both in `state.TASK_COMPLETION_NONBLOCKING_STATUSES` -- and an unsettled `petitioned` task (terminal, not done, outstanding for completion but not a review-ready blocker), which sends the plan to final review for a ruling (PRD v0.42 requirement B.1); settled `petitioned` tasks do not block it either; the claim is also refused while the gate of a plan phase before the last has not passed (§4.3) |
| `verify` | `task-verify.md` | one task's `id`/`title`/`successCriteria` | `{"task_id": {id}, "verdict": "verified"}`, or `{"task_id": {id}, "verdict": "rejected", "reason": ...}` -- the harness applies `validated`/`validation-failed`/`failed` and copies `reason` onto that task's `validationNotes` (task 118) |
| `review` | `review.md` | PRD (composite when present), `tasks.json`, workspace | `{"verdict": "verified"}`, or `{"verdict": "rejected", "reason": ..., "findings_path": "review-findings.md"}` with `review-findings.md` listing every unmet requirement -- the harness applies `succeeded`/`verified` or archives the approach from this payload (task 119) |
| `reflect` | `reflect.md` | the finished run's own records | `artifacts/reflection/report.md`, optionally `suggestions.diff`, plus `{"report_written": ..., "suggestions_written": ...}` (harness applies the `ok`/`error` verdict from this payload and the file check together, task 121) |

**Terminal is not the same as completion-blocking.** Two tuples in
`engine/state.py` answer two different questions and must not be read as one.
`TASK_TERMINAL_STATUSES` (`validated`, `completed`, `failed`, `skipped`,
`petitioned`, `superseded`) says nothing further moves the task on its own; it
decides when a plan phase is due (§4.2) and when steering-origin work no longer
holds the exit gate. Completion blocking (`state.task_blocks_completion`) says
whether the task stops a `plan_complete` claim: a task blocks unless its status
is in `TASK_COMPLETION_STATUSES` (`completed`, `validated`, `skipped`) or in
`TASK_COMPLETION_NONBLOCKING_STATUSES`. The two overlap and differ both ways.
`awaiting-validation` is not terminal and does not block (verify already tried
it this pass). `superseded` is terminal and does not block (its work moved to
the split's children, which block for themselves). `failed` is terminal and
blocks. `petitioned` is terminal and, while unsettled, blocks
`_outstanding_for_completion` but not `_review_ready_blockers()`, the predicate
the `plan_complete` check uses (§4.3): a plan whose only open items are
unsettled petitions goes to final review for a ruling, and a settled
`petitioned` task blocks nothing.

`planning` runs once per approach, then the `worker` loop (with `verify`
iterations interleaved in vigilant mode, §4.4), then `review` once the worker
signals completion; `reflect` runs after the run is already terminal and cannot
change how it ended. What runs next is decided from disk state, not from agent
narration: `_resume_point()` skips `planning` when the run dir already holds a
`tasks.json` with tasks and at least one completed iteration, continuing the
existing approach's worker loop; `planning` that produces no tasks abandons the
approach; the `worker` loop runs while budget remains, ending on an honoured
`"plan_complete"` verdict (§4.3), on a plan with nothing actionable left and at
least one `failed` task (§5.3), on three consecutive iterations that changed
nothing, or on exhaustion; `review` then decides the run. A plan that still
holds a blocked task when the worker loop would leave for review is an
`unreachable` dead end (§4.6) instead: it is never reviewed.

**A plan without phases is unchanged (PRD v0.37 decision 6, #313).** The plan
phases of §4.2 are opt-in: a plan whose proposal has no `phases` behaves
exactly as it did before the field existed. Its `tasks.json` has no `phases` key
and no task a `phase` key; its `events.jsonl` has no `phase_gate.*` event; its
`status.json` `planPhase` is `null` and its iteration meta has no `planPhase`
or `scope: "phase"`; its `review`, `verdict_gate`, `worker` and `verify`
prompts carry neither a `## Phase review` nor an `## Earlier phase reviews`
section and are byte-for-byte the prompts built with `phases` out of the
loop's inputs; and `scheduler.select_next_task(tasks)` and
`select_next_task(tasks, phases=None)` return the same sequence. A run
directory written by 0.36 -- stopped mid-worker, parked in `awaiting_input`, or
held `exhausted` -- loads on 0.37 and continues as a plan without phases. The
guarantee is tested by `tests/component/engine/test_plan_phases_no_phase_guard.py` and
`tests/component/engine/test_plan_phases_036_compat.py`.

**Stop states.** A run that is not working is in exactly one of four states,
each with one owner: `paused` (the operator paused it; `ralphctl pause`, the
hub or `POST /pause`; left by `unpause`), `awaiting_input` (the engine is asking
the operator a question), `exhausted` (a budget or a spend cap is spent, §4.5) and `running`
with `health: degraded` (an infra outage, §8). `awaiting_input` is the one place
the engine asks about findings. A judge -- `review` or the peer verdict gate --
that rejects with an unwaived blocking finding parks the run there when a
blocking finding is `curable: false` (`trigger: incurable`), when the reviewer
sets `raise_operator_gate` (`reviewer_escalation`), or when the approach's cure
rounds are spent (`cure_rounds_spent`). With the opt-in `confirm_last_cure_pass`
(v0.43 requirement A.8) a fourth trigger, `last_cure_pass`, parks a review or
peer-gate rejection at phase or final scope that the ladder would cure when
exactly one round is left of the approach's shared allowance; an otherwise-curing
answer with no number of rounds, like its timeout, starts that round and grants
none, while a waiver or replan answer keeps its usual outcome and spends no round. Its review park records the
rejection's signature (`rejectionSignatures`) exactly as the spent-rounds park does, so a ruling filed
while parked is scoped to it, and its answer record (`inputAnswer`, `input.answered`) carries
`trigger: "last_cure_pass"`. The engine writes `state:
"awaiting_input"` and the question (`inputQuestion`, §5.2) to `status.json`
before it waits, emits `input.parked` (§5.4), and leaves the approach
unarchived; the park is one edge per judge (review's and the peer gate's), whichever
of the three triggers held the run -- 0.35's three separate rejection holds are
gone -- and it never writes `paused`. `inputQuestion.expiresAt` is the park time plus the input timeout
(60 minutes by default) and `inputQuestion.onTimeout` names what the engine does
then: `cure_now` (a reviewer escalation with cure rounds left on the approach
cures from the remaining allowance), `next_approach` (archive and replan) or
`exhausted_approaches` (no approach left). The `awaiting_input` hold is left by
an **answer** (or by `abort`, which ends the run, §4.6): `ralphctl answer`, the
hub panel and `POST /answer`
reach one writer, `LoopSupervisor.answer` (§10.4). The operator waives or
accepts each finding (a finding not named is accepted; each waiver goes to the
clause-bound store, §5.1) and chooses cure rounds K (default 1). Every blocking
finding waived is `verified` on that judge's verdict and goes on to the peer
gate or finish -- except that a final review's waive-everything answer is
refused, with the park left held, while a petition put to it is unruled (§4.3);
`K >= 1` adds K rounds to the current approach's allowance and
cures the accepted findings at once -- the answer is that round's
authorisation, so the run does not park again on the same findings; `K = 0`
archives the approach and replans on approach + 1 over the current workspace
tree (no reset). `K = 0` with no approach left is refused, naming `--cure-rounds
K>=1` and `--approaches +N` (which grants N approaches, then replans), and `K >= 1`
with an accepted `curable: false` finding is refused, because cure rounds cannot
fix it. A ruling (`ralphctl rule`) is recorded but never releases the park, and a
bare `unpause` of an `awaiting_input` run is refused naming `ralphctl answer`.
`answer()` persists the outcome as `inputAnswer` and emits `input.answered`; the
parked step (`_step_paused`) carries it out from the judge's own position over
the same unarchived approach. Four `awaiting_input` parks carry no findings and
never expire: the commit-secret park (`kind: secret`, §4.6), the petition hold
(`kind: petition_hold`, §4.6), which `worker` raises when a held petitioned task
the prompt adjudication did not settle is all that remains actionable, and the
unchanged-review park (`kind: verified_unchanged`, §4.6), which `review` raises
instead of dispatching the final review a second time on the state a deferred
VERIFIED already judged, and which `verdict_gate` raises (`judge: verdict_gate`)
instead of dispatching the final peer gate a second time on the state its own
earlier verdict judged, and the dead-end park (`kind: dead_end`, §4.6), which a
dead end parks on under `dead_end: pause`. Each one also ends on `ralphctl abort`.

Prompt text resolves in one order: runtime overlay (written through the config
API) over the mounted `/config/prompts/<name>.md` over the built-in
`src/ralphd/prompts/<name>.md`. `PROMPT_NAMES` in `engine/config.py` names the
four the config surfaces enumerate: `planning`, `worker`, `review`,
`task-verify`.

`build_prompt()` appends a `## Job context` block naming the run state directory,
the workspace (or every mounted workspace name and path for a multi-workspace
job), the PRD file, `tasks.json`, `notes.md` and the artifacts directory, then two
conditional blocks: `## Docker siblings` when the host docker socket is mounted
(host-side paths, the mandatory two-label cleanup filter, the rule that the job's
own container is never removed) and `## Credentials` listing the `*.env` file
*names* placed at `~/.creds` with the sourcing rule — **never a value**. Pending
steering comes last (§4.6). The rendered prompt is written to
`iterations/NNNN/prompt.md`, so every iteration's exact input is recoverable.

`JobConfig.model_for(phase)` resolves each hat's model: an explicit
per-hat override (`model_overrides`/`models`), else the plain `model` field.
`None` means "whatever `pi` defaults to". An unrecognised hat name degrades
to `planning`'s own configured entry (`UNRECOGNISED_HAT_FALLBACK`), never to
some cheaper choice — a typo must never quietly downgrade a hat.

Task 006 retired the earlier `model_strategy`/`fast_model` phase→tier preset
table entirely (`quality-first`/`cost-optimized`/`balanced`, keyed by
`fast_model` falling back to `model`) — there is no implicit "fast" tier any
more without an explicit `models`/`model_overrides` entry naming it. A
job.yaml still carrying either retired key is translated deterministically,
at load time, into an equivalent `models:` table naming every hat
(`engine.config._migrate_legacy_model_config`), so an old run keeps
resolving to the models it always did; the two CLI surfaces
(`ralphctl start --model-strategy`/`--fast-model`, `ralphctl config set
model_strategy`/`fast_model`) are refused outright, naming the `models:`
replacement. `reflect` has its own table entry like any other hat. The
resolved reference is recorded per iteration (`meta.json`'s `model`, the
`iteration.start` event), so a run's model mix is auditable.

**The router is not a sixth phase (task 018, requirement E, #60 pillar 2).**
`_step_generic_hat` only ever calls `engine.router.decide()` when
`transitions.successors(state, vigilant)` returns more than one edge for the
current state — deterministic-first: a state with ≤1 legal edge (most states,
most of the time) never routes at all. When it does, `model_for("router")`
resolves the model through four rungs (task 003, #278 B.6): the dedicated
`router_model` config key first (`JobConfig.router_model`, env
`RALPHD_ROUTER_MODEL`, `job.yaml` key `router_model`), then
`model_overrides["router"]`/`models.router` if set, then the worker hat's
own `trivial` tier (`model_tiers["worker"]["trivial"]`) when a job.yaml
configures one, else `model` directly — `router` carries no strategy-tier
row of its own (the mechanism it would have had a row in is gone),
deliberately (a one-question classification never needs a per-strategy
tier; borrowing the worker's own `trivial` rung, when one is configured, is
the one exception).
The call is a single JSON question validated against `router.ROUTER_SCHEMA`
and the table's own legal edges, re-prompted up to `contract_retry_max` times,
bounded by `router_timeout_s` (`RALPHD_ROUTER_TIMEOUT_S`, default `60.0`,
surfaced as `GET /config`'s `budgets.routerTimeoutS`); a hang or an
unrecoverable answer falls back to the state's own declared choice
(`transitions.fallback_guard`/`ROUTER_FALLBACK`) rather than ever taking an
edge the table does not list. `LoopSupervisor._ask_router()` is deliberately
uncounted as work — no iteration slot, no `iterations_used` increment, no
`meta.json` — but its cost is not hidden (and, since v0.39, it is counted into
the `router` hat's and `total`'s spend counters and held to their caps, §4.5): each call gets its own transcript
under `artifacts/router/NNNN.jsonl` (a plain counter, not an iteration
directory) and its usage folds into `usage.byPhase["router"]` (§4.2) exactly
like the five hat phases, so a run's model mix and cost are auditable even for
the calls that never cost an iteration.

**Task-selection routing is the router's second question (task 002/003,
#278 B.1/B.4/B.5/B.6/B.7).** `engine.scheduler.select_next_task`'s
validation-failed and in-progress steps stay fully deterministic — the
router is never asked for either. Its pending step is routed too, but only
when `engine.scheduler.pending_candidates` finds 2 or more genuinely
runnable tasks (dependencies satisfied, not deferred) AND
`route_task_selection` (a `JobConfig`/`job.yaml` field, default `True` as of
task 003) is on; a single candidate never reaches the router, whatever
`route_task_selection` says. Routing is ON unless either opt-out is given at
start time: a `job.yaml` `route_task_selection: false` key, or `ralphctl
start --no-route-tasks`. `ralphctl resume` never rewrites this key, so the
value a run started with — on by default, or either opt-out — is replayed
unchanged on every later resume. When it is asked,
`LoopSupervisor._route_task_selection` calls
`router.decide_task_selection()` — a SEPARATE function from `decide()`
above, asked exactly ONCE with no contract retry — for one candidate task id
plus a one-line reason. Any of three causes falls back to the deterministic
pick ( `select_next_task`'s own choice) immediately: `"unparseable"` (an
absent/malformed answer, or one that fails `router.TASK_SELECTION_SCHEMA`),
`"non_candidate_id"` (a well-formed answer naming a task id outside the
candidate set) and `"timeout"` (no answer within `router_timeout_s`).

**The open plan phase gates task selection (PRD v0.37 requirement B, #313).**
On a phased plan (§5.3 `phases[]`) the **open phase** is the earliest phase
whose gate is not `passed` (the last phase once every earlier gate has passed).
`engine.scheduler.pending_candidates(tasks, phases=...)` and `select_next_task(
tasks, phases=...)` take the `tasks.json` `phases` list as an optional argument
(`_step_worker` passes it on every pass) and never return a task of a phase
**later** than the open phase, however satisfied its `dependsOn` and however
high its `priority`, while the earlier gate is `closed` or `reviewing`; it is
returned once that gate is `passed`. Absent or empty `phases` means no gating.
The gate is this argument, never a synthetic `dependsOn` edge. Only the pending
step is gated: the `validation-failed` and `in-progress` steps return their
task whatever its phase, because a claimed task is work already under way. The
router is shown only `pending_candidates`, so it never sees a later-phase task.
A task of a phase *before* the open one (a passed phase whose task an
`insert_cure_tasks` `invalidates` walk re-opened) is schedulable at once as
part of the open phase's work, and it never closes its gate again: a gate that
has `passed` stays `passed`.

**A due phase is reviewed before the next begins (PRD v0.37 requirement B.4/B.5,
decision 5, #313).** At the top of every `_step_worker` pass, after the steer
check and before a task is selected, the loop asks `_due_phase_for_review`: the
open phase is *due* when its gate is `closed` and every one of its tasks is
terminal (`state.phase_is_due`), and a due phase **before the last** runs its
phase review (§4.2) before any further worker iteration. The **last phase has no
gate**: it is never dispatched, never reads `reviewing` or `passed`, and writes
no `phase_gate.*` event or `artifacts/phase-reviews/` record. Its completion
reaches the whole-PRD final `review`, then the peer verdict gate, exactly as on
a plan without phases; only they produce `verified`/`succeeded`.

The `plan_review` entry is the router's other routed state:
`LoopSupervisor._route_with_router` asks `router.decide()` over
`plan_review`'s real peer-gate edges (`transitions.successors("plan_review",
vigilant, peer_plan_review=True)`) with `ROUTER_FALLBACK["plan_review"]`
(`plan_review_revision_bound_reached` → `worker`) as its deterministic pick.
The live peer gate itself, `_step_plan_review`, decides every reply from its
own verdict and disk state (an undecidable reply spends a revision directly,
task 016, #117 half B) and makes no router call, so a peer-gated run emits
no `plan_review` `router.decision` event from that step; the event is
emitted by the `_route_with_router` call, whichever caller makes it.

Every completed router call on either routed state — `task_selection` and
`plan_review` alike — emits one `router.decision` event (`events.jsonl`,
`LoopSupervisor._emit_router_decision_event`) carrying: `state`,
`candidateIds` (the task ids or edge targets considered), `deterministicPick`,
`choice` (what was actually taken), `reason` (the router's own one-line
reason on the task-selection axis; empty on the edge-based axis, which never
asks for one), `fallback` (bool) and `fallbackCause` (set iff `fallback` is
true), the resolved `model`, and the call's own `tokens`/`costUSD`. A
`task_selection` event also carries the optional `iteration`, the number of the
worker iteration whose task it selected (the router runs before the dispatch and
charges no iteration, so this is the next iteration number); an `iteration` is
absent from a `plan_review` event, which selects no task, and from an event
written before the field existed. `state.task_selection_call_entry` exposes it on
the router-call entry. This is
in addition to — never instead of — `usage.byPhase["router"]` accounting
(§4.2) and, for the `plan_review` axis only, `artifacts/router/
decisions.jsonl` (`ralphctl router`); `ralphctl cost` shows the router's
spend as its own `"router"` phase bucket regardless of which routed state
produced it, since `_ask_router` accounts every call the same way.

**The task-selection prompt's input and ordering rule (task 004, #278
B.2/B.3).** `router.decide_task_selection()` takes the FULL task dict for
every runnable candidate — never a bare id list — plus the deterministic
pick and `last_worker_iteration` (`{"task_id", "verdict",
"proposed_tasks"}`, the outcome of the worker iteration immediately before
this call, tracked by `LoopSupervisor._last_worker_iteration` and `None`
until one has run this approach). `router._task_selection_prompt` renders,
for every candidate: its `id`, `title`, the start of its `description` (or,
absent that field, `successCriteria` — the field every shipped plan's
tasks actually carry), `origin`, `priority` and `dependsOn`; the
deterministic pick; and the last worker iteration's own task id, verdict
and proposed tasks when one is known. The prompt's one fixed ordering rule,
`router.TASK_SELECTION_RULE`, is quoted into every call verbatim: pick the
task whose result the others depend on in fact, not only by `dependsOn`;
if a candidate changes the code another candidate measures (a fix before a
sweep of the same sha), the change goes first; `origin` and `priority` are
rendered as plain candidate fields, inputs the rule reasons over, never a
ranking the prompt applies on its own; when no candidate's text gives a
reason to reorder, take the deterministic pick. The answer schema is
unchanged by any of this: one candidate id plus a one-line reason
(`router.TASK_SELECTION_SCHEMA`).

**A contract re-ask is not an iteration either (task 001 requirement B, task
004).** `LoopSupervisor._ask_contract_fix()` is the uncharged channel every
`contract_enforcement.enforce_contract` retry ladder calls as its `respond`
once a hat's response fails `contracts.validate_payload` or its semantic
sibling check: it states the validation errors verbatim and asks ONLY for the
corrected final payload, never the hat's own task prompt again, so a re-ask
can fix a payload's shape but can never hand the hat a second bite at doing
more workspace work. Built directly on `_ask_router`'s own precedent, it is
uncounted as work the same way, by the same construction (its cost still
counts against the repaired hat's and `total`'s spend caps, §4.5): no iteration slot, no
`iterations_used` increment, no `meta.json` (`loop.py` never calls
`_run_iteration_once` or touches `self.iterations_used` from inside it).
Each call gets its own transcript under `artifacts/contract/NNNN.jsonl` (a
plain counter, `loop.py:2963-2966`, not an iteration directory), and its
usage folds into `usage.byPhase["contract"]` (§4.2, `loop.py:2982`) — kept
out of `"router"`'s bucket because the two uncharged channels answer
structurally different questions (which edge to take, versus what the
corrected payload is) — so a run's cost is auditable even for the calls that
never cost an iteration or a retry against `contract_retry_max`. The re-ask
runs on the offending hat's own model (`self.cfg.model_for(hat)`, task 004),
not a fixed `"contract"` lookup, so the repair stays inside the tier that
made the mistake.

**A worker reply whose last line is not a verdict is repaired, never dropped
(PRD v0.29 requirement C, #281, task 005).** `_step_worker` used to read
`last_nonblank_line(result.final_text)` opportunistically: a last line that
was not JSON, or a JSON object with no `verdict` key, fell through as silent
no-progress, with no event at all. Three shapes now, tried in this order,
every time the last non-blank line is not already a JSON **object carrying a
`verdict` key** -- never merely "not a schema-valid `verdict` payload": a
last line that IS a JSON object with a present `verdict` key, however
schema-invalid that value turns out to be (e.g. `{"verdict": "done"}`, and
`{"verdict": null}` too -- the test is the key's presence, never its value), skips
all three shapes below entirely -- including shape 1's fenced-recovery scan,
elsewhere in the SAME reply, even when it would have validated -- and takes
the pre-existing generic schema-repair ladder instead, exactly as it did
before this task:

1. **Fenced recovery first, no model call.** `_extract_validated_fenced_
   payload("worker", result.final_text)` -- the SAME zero-call channel
   `_ask_contract_fix` already tries before any re-ask -- scans the whole
   reply (prose and all) for a fenced ```json block that validates against
   the worker contract. A payload it returns is used exactly as if it had
   been the last line, and `contract.recovered` is emitted with `hat:
   "worker"`, `source: "fenced"` (§5.4) -- the iteration-22 shape.
2. **Then the ladder, for a reply that is a JSON object but carries no
   `verdict` key** -- the iteration-17 shape, e.g. `{"task": ..., "status":
   "complete"}`. No fenced payload having validated, the reply goes through
   the existing worker contract ladder (`contract_enforcement.enforce_
   contract` with `_ask_contract_fix` as `respond`), bounded by
   `contract_retry_max` exactly like every other worker verdict site; attempt
   0 reuses this already-completed iteration's own final line, so a payload
   that was already repairable costs no extra model call either.
3. **Prose stays prose.** A reply whose last non-blank line is not a JSON
   **object** at all -- plain chatter, a bare JSON scalar/list (e.g. `[1, 2,
   3]`), or the retired `<promise>COMPLETE</promise>` whole-plan marker
   (which drives no decision here, same as before this task) -- makes no
   model call, never enters the ladder, and emits exactly one `worker.
   verdict_absent` event naming the task id, with no reply text (§5.4). This
   is the ONLY shape this event fires from: a last line that IS a JSON
   object -- whether shape 2's ladder repairs it or exhausts unrepaired, or
   shape 1 never even got that far because `verdict` was present-but-invalid
   (the note above) -- never emits `worker.verdict_absent`, exhaustion
   included; `contract_enforcement.enforce_contract` has already emitted
   `contract.violation`/`contract.agent_fault` for that record instead.

### 4.2 Iterations, approaches and the composite PRD

An iteration is one agent subprocess and one directory, `iterations/NNNN/`
(4-digit, zero-padded, monotonically increasing). A restarted engine seeds its
counter from `RunDir.max_iteration_number()`, which counts only iteration
directories whose `meta.json` has an `endedAt`, so a slot left half-written by
a killed process is reused and a finished one is never renumbered. What is
reused is the *number*: `RunDir.begin_iteration_dir()` first moves the crashed
attempt's `prompt.md`, transcript and partial `meta.json` into
`iterations/NNNN/attempts/NN/` (§5.5), so the resumed attempt cannot overwrite
the record of the iteration that died — the one an operator most wants to read.

An *approach* is one full attempt at the PRD: plan, work, review. Approaches
run sequentially from 1 to `max_approaches` (`--max-approaches`, default `3`)
and **share one iteration budget** — approaches bound how many times the job
may start over, not how much work it may do.

**The first phase's start head (PRD v0.37 requirement B.3, #313).** On a phased
plan `startHead` is the workspace HEAD recorded when a phase becomes the open
phase (`state.record_phase_start_head`, written once). The first phase's is the
HEAD at the end of planning, recorded by `_step_planning` in the same write that
first stores the accepted plan, so it includes anything the planning iteration
itself committed. A resumed run whose planning was skipped keeps the value on
disk, and an unreadable HEAD (no git) leaves `startHead` `null`. A plan with no
`phases` records nothing.

**The phase review (PRD v0.37 requirement C.1, C.3, C.4, decision 2, #313).** A
due phase before the last (§4.1) is judged by the `review` hat in phase-scoped
mode (`LoopSupervisor._run_phase_review`): no new hat and no new loop phase,
review's model and harness. The dispatch sets the phase's gate to `reviewing`
(from dispatch until the verdict is applied), emits `phase_gate.due`, and
records `planPhase` and `scope: "phase"` in the iteration's `meta.json`. The
prompt gains a `## Phase review` section (`_phase_review_context`, folded in by
`_review_extra_context`) holding the phase's `id`, `title` and `reviewFocus`;
each of its tasks with `status`, `successCriteria`, `verifyNotes` and
`validationNotes`; the diff range `<startHead>..HEAD` (rendered per repository, exactly as the confirmation review's range is, from the phase's optional `startRepoHeads` on a workspace that mounts several checkouts, with an unresolved endpoint shown as `unknown`); and four rules: judge
only the PRD requirements this phase's tasks claim, check them against the live
workspace and anything the phase produced that still exists, do not judge later
phases' work, and report through the normal `review` contract and findings
(`severity`, `curable`, `clause`, `cured_when`). A final review, and every
review on a plan without phases, carries no such section.

**Records and the pass.** Each verdict is written to `artifacts/phase-reviews/
<phase>-r<round>-<judge>.json` (verdict, findings, reason, iteration number,
`startHead`, the HEAD reviewed) and `.md` (the findings markdown), and both
paths are appended to `phases[].records` the moment the verdict's files are
written -- before the peer gate or any later judge runs, so a stop, a park, a
crash or a judge with no verdict after it never loses a completed verdict, and
a re-dispatch writes its verdicts under a new round's distinct paths without
touching the earlier ones; the round is one more than the number of review
records the phase already holds. The phase review's findings files and
early-verdict checkpoint are cleared once its verdict is recorded, so a later
review never reads them. A `verified` verdict (including a rejection whose
findings are all residual) sets `gate: "passed"`, emits `phase_gate.passed`, and
makes the next phase the open phase: its `startHead` is recorded as the current
HEAD (`state.record_phase_start_head`, written once), and its tasks are then
scheduled. The last phase has no gate and no record (§4.1).

**The phase-scoped peer gate (PRD v0.37 requirement C.2, #313).** With
`peer_verdict_gate` on, a phase review that passes is followed by the peer
verdict gate over the same phase (`_run_phase_peer_gate`): the `verdict_gate`
hat is dispatched inside the phase review's scope, so its prompt carries the
same `## Phase review` section (a final peer gate's prompt carries none), and it
stays as blind as ever -- the section holds the phase's tasks and diff range,
never review's verdict or reason. Its verdict is recorded as
`artifacts/phase-reviews/<phase>-r<round>-verdict_gate.json` / `.md` (same
fields as the review's, in the same round) and appended to `phases[].records`.
The gate stays `reviewing` until the peer approves; an approval sets `passed`
as above, and a rejection or a peer with no usable verdict leaves the gate
`closed`. A peer verdict labelled `rejected` whose valid structured findings
channel (`verdict_gate_findings_json_file`) holds only residual findings is an
approval, exactly as the same shape is for the phase review: the label is
recomputed from the findings (`review.verdict_recomputed`, carrying `planPhase`),
the residuals stay in the recorded verdict, and the pass then goes through the
ordinary pass preconditions below -- no cure, park or approach exhaustion
follows from residuals. A missing, unreadable or invalid findings channel is
never a pass. With the peer gate off, a passing phase review opens the gate
itself.

**What a pass waits for (PRD v0.37 requirement C.4, #313).** A passing phase
verdict (and a passing peer verdict) is honoured only when `_phase_pass_blockers`
is empty, the phase's analogue of `_terminal_success_blockers`: an unsettled
steering file (or one on the deferred-redelivery queue), a non-terminal
steering-origin task, or a non-terminal cure task (`state.is_review_cure`: a review-cure-origin task, or, whatever its own origin, a replacement whose `supersedes` chain reaches a review-cure task of the current cure pass, PRD v0.42 A.2). The last two
count only the tasks of the phase being passed (`state.steering_origin_
outstanding` / `state.review_cure_origin_outstanding` take a `phase`), so an
open later-phase task of either origin never holds this gate. When a blocker
holds, the verdict is still recorded but the gate returns to `closed` and the
phase is not parked: the worker pass settles steering first (the `steer` hat
runs ahead of any dispatch), and the phase is due again once its tasks are
terminal. A passing review whose petition adjudications inserted a remedy task
is such a case -- the remedy is a review-cure-origin task of the petitioned
task's phase, so the gate stays `closed` until the remedy is terminal, and the
re-review is a confirmation review.

**Curing a rejected phase (PRD v0.37 requirement D.4, #313).** A phase review
(or its phase-scoped peer gate) that rejects with blocking findings the ladder
would cure -- the budget is not spent, not every blocking finding is waived,
none is `curable: false`, the reviewer set no `raise_operator_gate`, and the
approach has a cure round left (`LoopSupervisor._phase_ladder_decision` runs
`ladder.decide` over those facts, the same function the final review's and the
final peer gate's rejections climb) -- takes the cure rung
(`_take_phase_cure_pass`). The blocking findings become cure tasks through
`state.insert_cure_tasks(..., phase=<the phase's id>)`, so they sit in that
phase (§5.3); the pass's `cure-lineage.json` entry carries `planPhase`; one
round is counted against the approach on the counter the judge draws on
(`curePasses` for the phase review, `gateCurePasses` for the phase peer gate),
so the **cure allowance is shared**: a phase-gate cure round reduces the rounds
left to every other phase, to the final review and to the final peer gate on
the same approach (`_cure_rounds_used` / `_cure_rounds_allowed`, the allowance
`cure_pass_ceiling` plus the approach's top-ups; a fresh approach starts at
zero). The phase's `rounds` goes up by one, the gate stays `closed`, the phase
is not parked, and `phase_gate.rejected` is emitted with the
blocking-finding count. The worker pass runs the cure tasks (they belong to the
open phase); when they are terminal the phase is due again.

**The confirmation re-review of a phase (PRD v0.37 requirements C.4 and D.4).**
The next review of a phase after a cure is a confirmation review, scoped to that
phase: its prompt carries the `## Confirmation review` section built from the
phase's own latest granted cure pass (the pass's cure task ids with `clause` and
`cured_when`, the diff range from that pass's `preCureHead`, or one range per checkout from its `preCureRepoHeads` on a workspace whose root is not itself a checkout, the three checks,
and the `reopens` / `regression` linking and downgrade rules, unchanged). A
phase review whose petition adjudications inserted a remedy task (the passing
review above) is re-reviewed the same way once the remedy is terminal: the
section names the remedy task under "Petition remedy task(s)", and a remedy
with no granted pass in the phase is enough. **Cure lineage is scoped by phase.**
`LoopSupervisor._latest_granted_cure_pass` (and every reader that picks "the
latest granted pass": `_is_confirmation_review`,
`_confirmation_review_listed_cure_task_ids`, `_confirmation_review_context`,
`_cure_pass_targeted_roots`) filters on `planPhase`: a phase review sees only
its own phase's passes, and the final review and the final peer gate see only
the passes that carry no `planPhase`, which are their own. A phase-1 cure
therefore builds no `## Confirmation review` section for the first final review,
and a phase-2 re-review never cites a phase-1 cure task.

**The phase rejection ladder (PRD v0.37 requirement D, #313).** A rejected phase
climbs the same ladder the final review and the final peer gate climb (the one
above), with the phase as its scope, for the phase review and for the
phase-scoped peer gate alike. `LoopSupervisor._phase_ladder_decision` gathers
the verdict's own facts and `ladder.decide` names the rung:

1. **Budget spent** -> `exhausted`: the iteration budget or the job deadline is
   spent when the verdict lands, so the run takes the `("tail",)` exit and
   holds `exhausted` (`exhaustedBudget: iterations` or `time`, §4.5), whatever
   the rejection said. The gate stays `closed`.
2. **Every blocking finding waived** -> a pass: the rejection is treated as
   `verified` (`rejection.waived`, carrying `planPhase`). The pass goes on
   through the same preconditions as any pass: a phase review's waived
   rejection is followed by the peer gate when it is on, and a pass still waits
   for the phase's steering-origin tasks and its cure tasks (`state.is_review_cure`,
   replacements of a current-pass cure included).
3. **Park** -> `awaiting_input`, when a blocking finding is `curable: false`
   (or the rejection carries no structured findings to cure), the reviewer set
   `raise_operator_gate` (an optional field of both the `review` and the
   `verdict_gate` contract, so the phase review and the phase-scoped peer gate
   each park on all three; the final peer gate does not read it), or the
   approach's cure rounds are spent. `inputQuestion.planPhase`
   names the phase (§5.2), the park's `pauseReason` is
   `phase_gate_operator_input_needed`, the gate stays `closed`, and the run
   leaves `worker` for `paused` on the `phase_gate_operator_input_needed` edge;
   the findings files stay on disk until the answer is carried out. The
   answers are the v0.36 ones (`ralphctl answer`, §10.4): **K >= 1** adds K
   rounds to the approach's allowance and cures the accepted blocking findings
   in that phase (`_take_phase_cure_pass`, as the cure rung above), leaving
   `paused` for `worker`; **every blocking finding waived** sets the gate
   `passed` (`phase_gate.passed`, the peer gate still running after a phase
   review's waiver when it is on); **K = 0** archives the approach (its
   findings files go into the archive and feed the next approach's composite
   PRD) and replans on approach + 1 over the same workspace tree, or holds
   `exhausted` (`approaches`) with none left. An unanswered park takes the
   outcome `inputQuestion.onTimeout` names (`input.timed_out` carries
   `planPhase`), and with `operator_input_needed_pause: false` it resolves at
   once the same way. A restarted engine over a phase park resumes at `paused`
   with the question and its `expiresAt` kept.
4. **Cure** -> the rung above (`phase_gate.rejected`).
5. **A judge with no verdict** after the existing retries (a crash, a timeout,
   a truncated or unparseable reply) is an infra fault under the outage budget,
   never a rejection and never a pass: `_park_judge_no_verdict` asks the hat
   again after each backoff as a fresh first attempt. That covers both judges'
   unreadable replies too: the phase review's unreadable verdict claim or
   unusable findings channel (`review.contract_fault` with `planPhase`, then
   `review.no_verdict` with `reason` `unreadable_verdict` or
   `unusable_findings`), and a phase-scoped peer reply that the
   contract ladder and every judge retry left crashed, unparseable or
   schema-violating (`verdict_gate.no_verdict`, `reason: "unparseable_reply"`)
   -- where the final peer gate keeps its safe-default rejection for such a
   reply, the phase-scoped one never reads it as a rejection. A judge iteration
   the engine cut short in a phase scope -- a crash (an abnormal exit,
   including a death by signal such as SIGSEGV) or the engine's own timeout
   (the full `iteration_timeout_s` or the startup-window watchdog, whether the
   agent exits on the engine's SIGINT or needs the SIGKILL after the grace) --
   is read as `judge_crashed` / `judge_timed_out`
   on both judges: it gets the `judge_retry_max` retries (`review.retry` /
   `verdict_gate.retry`) and then `_park_judge_no_verdict`, instead of the
   `review_interrupted` self-loop that would spend the job's remaining
   iterations. Partial text the judge printed before it was cut short does not
   change that reading. An operator interrupt is told apart from these by the
   engine's own record of a `POST /interrupt` that reached the iteration, never
   by the agent's exit status (the runner marks every death by signal
   interrupted, the engine's own timeout signals included). An operator
   interrupt and a run that is aborting keep
   the `review_interrupted` handling, as does the final review (outside a phase
   scope), and a timeout with an early-verdict checkpoint on disk keeps its
   salvage. When the outage budget is spent,
   or no budget remains, the run ends `failed` with verdict `unreviewed`
   (`gateRejectionEnding: "no_verdict_output_truncated"`), resumable with
   `ralphctl resume`. The gate stays `closed`, no cure task is inserted and the
   approach is not archived.

**From the last phase to the final review (PRD v0.37 decision 5 and requirement
E, #313).** The last phase has no gate (§4.1): when its last task is terminal the
worker pass takes the ordinary `worker -> review` edge, and the next judge
dispatched is the final `review` -- its iteration meta carries neither `scope`
nor `planPhase` and its prompt no `## Phase review` section -- with no phase
review and no phase-scoped peer gate for the last phase in between. With
`peer_verdict_gate` on, the final peer gate follows that review. Only the final
review and the final peer gate can end the run `verified` / `succeeded`: a
phase's pass leaves `status.json` `state` at `running` with no verdict, the next
dispatch is the following phase's worker iteration, and a phase review's verdict
is never recorded as the approach's own `review` verdict
(`approach.verdict_recorded` / `approach-metadata.json` hold the final judges'
only). The phase-scoped peer gate's iteration meta records `planPhase` and
`scope: "phase"` like the phase review's.

*The final review's context.* On a phased plan, the final review's prompt
(`_review_extra_context`) and the final peer gate's prompt
(`_dispatch_verdict_gate`) gain a `## Earlier phase reviews` section
(`_earlier_phase_reviews_context`) once a phase holds a record: every
`phases[].records` verdict file in phase order, each with its phase, round,
judge, verdict, reason and findings (severity, clause, evidence), followed by
three rules -- these are earlier verdicts, not evidence; the judge may re-check
anything they cover; it must not reject a requirement only because the evidence a
passed gate saw was later destroyed by a planned step. A phase-scoped judge
carries `## Phase review` instead, and a plan without `phases` carries neither
section.

*Archiving and the next approach.* `_archive_approach` copies
`artifacts/phase-reviews/` into `approaches/NN/phase-reviews/`. A new approach
plans afresh: its accepted plan stores its own `phases` (or none), every gate
`closed`, rounds `0` and records `[]`, and `_step_planning` empties
`artifacts/phase-reviews/` (after copying whatever an unarchived earlier approach
left there into that approach's archive) before the new plan is first written,
so no phase, gate, round or record is carried over.

*The run record.* On a phased plan `run-record.json` gains `planPhases` (each
phase's `id`, `title`, `gate`, `rounds` and `records` paths) and `taskListing`
(one `{id, phase, status, title}` row per task), rendered as the `## Plan phases`
section and a `## Tasks` table with a phase column (`run_record.
PHASED_RECORD_SECTIONS`, §11.3). A plan without `phases` writes neither key and
renders neither section.

**Resuming a phase review (PRD v0.37 requirement C.5, #313).** A gate still
`reviewing` on disk means the process died between dispatch and verdict.
`_resume_point` (ahead of the mid-review case, which would run the final
review) marks each such phase (any phase before the last) for re-dispatch,
carrying the `edge` the interrupted dispatch's `meta.json` named, removes the
review channel files the dead attempt may have left, and resumes in `worker`.
The worker pass's top-of-pass check (`_due_phase_for_review`) takes a marked
phase first, **whether or not its tasks are all terminal**: a phase review
reached through a B.7 worker-exit backstop ran over a phase with nonterminal
tasks, and the ordinary due predicate would not offer it again. The phase review
is then a fresh first attempt (same round number, since no record was written;
the review and, when on, the peer gate both run again) before any worker
iteration. The gate stays `reviewing` on disk until that dispatch, so a second
crash resumes the same way. It never resumes into the final review.

**No worker exit reaches the final review past a closed gate (PRD v0.37
requirement B.7, #313).** While a gate before the last phase is not `passed`,
each `worker -> review` edge in `transitions.TABLE["worker"]` --
`verdict_ready`, `blocked_with_failures`, `doomed_plan_unverifiable` (declared, no longer
taken: an unreachable plan is a dead end, §4.6),
`petition_held_no_task_bound` and `unsatisfiable_and_nothing_left` --
when the plan holds no blocked task (a plan that does is an `unreachable` dead
end, §4.6, and gets neither review) dispatches the phase review of the open phase (`_run_phase_review`, scope
`"phase"`) instead of the final review, and the dispatch carries the edge's own
reason as `edge` on `phase_gate.due` and in the iteration's `meta.json`. The
loop then stays in `worker` (the redirect takes no `review` transition, and the
final review is not run). `LoopSupervisor._open_gate_before_last` answers
whether the redirect applies: it is `None` on a plan without phases and when the
open phase is the last. `stagnation_exhausted` is not redirected: a stagnant
approach is still archived and replanned, phased or not, and the absorption
cap's forced verify (`taskAbsorptionStreak`) is unchanged.

| an approach ends because | archived | composite PRD rewritten |
|---|---|---|
| `planning` produced no tasks | no | no |
| three consecutive worker iterations changed nothing (the no-progress guard) | yes | no |
| `review` rejected it and the rejection ladder (below) resolved it as an unanswered park (`operator_input_needed_pause: false`, or `ralphctl answer --cure-rounds 0`) | yes | yes |
| `review` itself was cut short by the engine, with no budget/wall clock left to re-ask (`review_unjudged_at_budget_end`, v0.10 requirement A, #72) | no | no |
| `review` ran to completion but never produced a parseable verdict across its whole contract ladder, with a reply that was not empty (the unreadable-verdict guard, GH #209 defect 2; an empty reply is retried as a judge no-verdict). Review is first retried `judge_retry_max` times as a fresh uncharged iteration (`review.retry`, its `reason` naming that guard); when every retry also fails, review is asked again over the same approach under the infra outage budget; a spent budget ends the run `failed`, verdict `unreviewed` (§4.2) | no | no |
| `review` ran to completion with a legible verdict claim, but its own REVIEW CONTRACT CHANNEL never became usable across the whole contract ladder -- a present-but-invalid findings sidecar, a `verified` claim contradicting a blocking finding, a curable finding with no `cured_when`, or a stray/wrong-typed field elsewhere in the payload's own closed schema (the unusable-findings guard, v0.23 requirement C.2/C.3, #219). Same route as the row above: the `judge_retry_max` retries (their `reason` naming that guard) first, then the outage budget | no | no |

Archiving is `_archive_approach()`: copy `tasks.json`, `notes.md` and
`review-findings.md` into `approaches/NN/`. The next approach starts from a
fresh plan.

**Operator waivers are clause-bound and survive every replan (v0.36, #304).**
An operator's waiver of one judge finding is stored as one file,
`<run_root>/waivers/NNN.json`, written only by `state.write_waiver` (through
`RunDir.add_waiver`) and read only by `state.waiver_entries`. Each file holds the
PRD `clause` the finding cites, the `finding` text, the `judge` that raised it,
a `ts` timestamp and the operator's `note`. A waiver is bound to its clause and
finding text, never to a task id (ids restart at `001` after a replan) and never
only to a rejection signature (a re-worded finding changes the signature while
the clause stays). `_archive_approach()` and a replan neither move, rewrite nor
prune the directory, so approach N+1 reads exactly the waivers approach N did.
`LoopSupervisor.build_prompt()` appends an `## Operator waivers (authoritative)`
section, listing every stored waiver with its clause, finding, judge, timestamp
and note, to every `review`, `verdict_gate` and `planning` prompt; the section
is absent when nothing is stored. `review.md`, `verdict_gate.md` and
`planning.md` each carry the matching `## Operator waivers` rule: a listed waiver
is authoritative and unconditional, a judge does not re-raise it against its
clause, and planning does not plan work whose only purpose is to cure it.

**A rejected review — and only a rejected review — regenerates the composite
PRD.** `_write_composite_prd()` writes `composite-prd.md`: the original
`prd.md` verbatim, then a `# Previous attempt history` section appending, per
archived approach, its `notes.md` under `### Final notes` and its
`review-findings.md` under `### Review findings (unmet requirements)`, closing
with an instruction to address all findings and not blindly repeat the previous
approach. `state.prd_path()` is the single decision of which file *is* the run's
PRD — the composite when it exists, the original otherwise — shared by the
prompt builder and every PRD reader, so the next approach plans against the
accumulated history rather than the original text alone.

**An interrupted review is not a rejection (v0.10 requirement A, #72).**
`LoopSupervisor._review_interrupted()` reads the `IterationResult` itself --
`interrupted`, a timed-out or `no_traffic_timeout` result, or a non-`0`/non-`None`
`exit_code` -- to tell "the engine cut this attempt short" apart from "the
iteration ran to completion and replied with nothing `_review_verdict` could
parse"; it is the only thing that routes a review iteration onto the two
edges named below (GH #209 defect 2 added a third, separately declared exit
for a completed iteration whose verdict claim was never readable — the next
paragraph).
With budget and wall clock left, `_run_review_iteration()` self-loops in
place on the `review_interrupted` edge and re-asks at no cost to the
approach — the same shape as `planning`'s `instant_failure_streak` and
`worker`'s `no_verdict_yet`. With none left, `_step_review` advances straight
to `finishing` on `review_unjudged_at_budget_end` (see the table above): no
archive, no `review rejected approach N` log line, no composite PRD, and the
approach counter does not move. This closes the incident recorded at
`selfdev-v09-fsm-loop` iteration 183, where the clock cutting a review
attempt short was scored as review's own judgement.

**Nor is a review that never produced a parseable verdict (GH #209 defect
2).** A review iteration that DID run to completion but whose own verdict
claim was unreadable — no parseable object at all, or a `verdict` absent or
outside `HAT_SCHEMAS["review"]`'s `verified`/`rejected` enum — in the reply
the run was CHARGED for, and whose ladder then exhausted without ever
returning a repaired payload (the uncharged re-ask answers are discarded on
exhaustion, so the charged reply is also the text `_review_verdict` re-reads
and the only verdict claim the engine still has in hand), is recorded on
`LoopSupervisor._review_contract_unrepaired` by `_review_contract_ladder`,
and `_step_review` hands it to `LoopSupervisor._review_contract_fault`
(v0.36 requirement F.3): an infra fault under the unchanged outage budget and
retry schedule (`_judge_fault_backoff`). The approach is left unarchived, no
composite PRD is written, no `review rejected approach N` log line is
emitted and the approach counter does not move. After each backoff review is
asked again over the SAME approach (the `review -> review`
`review_judge_fault_retry` self-loop); once the budget is spent `_step_review`
takes the declared unreadable-verdict edge to `finishing` and the
run ends `failed`, verdict `unreviewed`, resumable with `ralphctl resume`. It
never pauses. A
still-broken payload does not fall through to `_review_verdict`'s "not
verified" default to be scored as a substantive rejection, so
`$.verdict: 'fail' is not one of ['verified', 'rejected']` — pure schema
pedantry — does not archive an approach or write a composite PRD for a
successor that need not exist.

**Nor is a review whose verdict claim was legible but whose findings channel
never became usable (v0.23 requirement C.2, #219).** The discriminating
sibling of the paragraph above: a review reply whose OWN verdict claim IS
legible (a schema-valid `verified`/`rejected` word) but whose ladder still
exhausted because the FINDINGS CHANNEL it re-asked over never re-validated
-- a present-but-invalid sidecar, a `verified` claim contradicting a
blocking finding, or a curable finding with no `cured_when`
(`LoopSupervisor._review_contract_ladder`'s own `findings_channel_unusable_
reply`, requirement C.1/task 010) -- is recorded on `LoopSupervisor._review_
findings_unusable`, and `_step_review` routes it through the same
`_review_contract_fault` outage-budget retry, checked immediately after the
shape above for the identical reason: there is no rejection to classify off a
channel the engine itself cannot trust. The approach is left unarchived, no
composite PRD is written and no cure pass is opened; review is asked again
over the SAME approach after each backoff, and a spent budget takes the
declared unusable-findings edge to `finishing`, ending the run
`failed`, verdict `unreviewed`. The three shapes above do not fall
through to the ordinary rejection ladder, so none archives the approach or
writes a composite PRD off a findings channel the engine itself cannot
read.
**The peer verdict gate's findings sidecar is held to the same rule (v0.42
A.1).** A `rejected` gate claim whose `verdict-gate-findings.json` carries a
curable blocking finding with a missing, blank or unusable `cured_when`
(`findings.curable_findings_missing_cured_when`,
`transitions.review_cured_when_errors`, the checks review's ladder makes) is
refused on the gate's contract ladder (`LoopSupervisor._verdict_gate_read_reply`)
and re-asked. A `cured_when` that is not a string at all (`null`, a number, a
list) also fails `FINDING_SCHEMA`, so where the schema read refuses the
sidecar the engine applies the same rule to the file's raw entries
(`_gate_findings_cured_when_errors`): the schema refusal never hides the
finding from the re-ask. The sidecar is a file, and a re-ask forbids workspace work, so
the re-ask (`_ask_gate_findings_fix`) asks for the corrected verdict payload
with the complete corrected findings list under a `findings` key; the engine
writes that list to the sidecar (only after every finding validates) and
re-reads the file on the next attempt, never the reply. Once a validation
has found the sidecar invalid the contract stays unsatisfied, whichever verdict a later reply
claims, until a re-ask reply carries a complete corrected findings list that
the engine validated and wrote, and the sidecar reads back as exactly that
list, schema-valid with a usable `cured_when` on every curable blocking finding
(`_gate_channel_errors`; a file that reads back as some other valid list is
unrepaired, and so is a valid file put in place after that validation and
before any repair; every check of one validation judges a single read of the
file, and the cure is built from the list that read returned, kept on the
supervisor, never from a later re-read; the re-ask choice and the
exhaustion outcome both take the channel as the latest validation judged it,
so a list put back after that read-back differed from the reply still gets a
findings re-ask and leaves a spent ladder unrepaired, as does a repair whose
reply never reached a validation): a verdict-only retry (even a `verified` one) cannot
approve over the unrepaired channel, and neither can an absent, truncated or
otherwise replaced sidecar that no reply carried. No sidecar content or
reply content stops the ladder before that outcome: a sidecar that is not
UTF-8, a directory, JSON nested past the parser's limit, or an integer past
the interpreter's digit limit is quoted or named in the next re-ask and reads
as unrepaired, and a reply nested past that limit or holding such an integer
is an ordinary malformed reply (the interpreter's limit is not raised). The same ladder runs
for the final peer gate and the phase-scoped one, and `FINDING_SCHEMA`'s
`required` list is unchanged. When the ladder is spent with the field still
missing or the channel unrepaired, `_gate_findings` reads the sidecar as unusable: no cure task is
inserted, no cure pass is charged, and the outcome is the gate ladder's
existing exhaustion outcome for an unrepaired payload (the approach is
archived and a composite PRD written on the final gate; the no-verdict park of
`unparseable_reply` in phase scope), with the same `contract.agent_fault`.
`contract.agent_fault` (already emitted by
`contract_enforcement.enforce_contract`) is the witness; no new event is
added. Three existing bounds stop a permanently-broken reviewer spinning:
`contract_retry_max` inside one pass, the infra outage budget
(`infra_outage_budget_s`, the same episode bound and backoff schedule every
infra fault gets, §8.4) across passes, and the iteration/wall-clock budget
behind every retried attempt. A failed attempt is refunded like any infra
retry, and the backoff waits publish `infraWait` and credit the deadline the
way an infra wait does. Two things are deliberately narrower
than "the ladder exhausted": an exhaustion over the review's FINDINGS SIDECAR,
or over a stray or wrong-typed field elsewhere in a payload whose own
`verdict` is legible, keeps the ordinary rejection path (a judge that said
"rejected" for a stated reason HAS rendered a verdict, whatever else its
payload got wrong); and `_verify_contract_ladder`/`_verdict_gate_verdict`
still turn their own exhaustion into a substantive negative. One tolerance is
added alongside, `transitions.normalize_negative_verdict`: a `verdict` of
`fail` or `failed` is rewritten in place to `rejected` before the ladder is
entered at all, witnessed by `review.verdict_synonym_normalised`,
one-directionally — no synonym maps to `verified`, so a wrong guess can only
land on the negative word, and from there the payload is treated exactly like
a literal `rejected` — `_review_verdict`'s own correction of an all-residual
refusal (`review.verdict_recomputed`) included, so a hat that writes `fail`
while filing only residual findings can still reach `succeeded`, on its own
findings, exactly as it would have with the compliant word.

**The same discrimination covers every other hat-driving path (v0.10 task
004, #72).** `_iteration_cut_short_by_engine()` is the predicate
`_review_interrupted()` now delegates to, factored out so the identical
engine-side-cutoff test applies wherever a hat attempt or a planning
attempt can be cut short: `_step_generic_hat()`'s per-state retry (any
hat wired through the generic table executor, not only `review`) self-loops
in place while budget/wall clock remain and, once they do not, ends via
the ordinary tail with no `_abort_reason` set — an engine-side cutoff
never reads as a contract violation over a payload nobody produced.
`_one_planning_attempt()` gets the same carve-out `instant_failure_streak`
already had: an interrupted planning attempt is retried in place rather
than handed to `plan_ingestion.enforce_plan_ingestion` as an ordinary
attempt, which would otherwise burn one of that method's finite
contract retries on something the model never got a fair shot at. Two
paths already had the right shape and needed no fix: `_step_worker`'s
no-progress counter already excludes `result.interrupted` explicitly, and
the reflect path (`_reflect_failure`/`_record_reflect_outcome`) cannot
rewrite the run's own `state`/`verdict` regardless of whether the
reflection attempt itself was cut short.

**A run that has earned `COMPLETE` does not lose it to the clock (v0.10
requirement B, #72).** `review_unjudged_at_budget_end` (just above) stops
the approach being burned; this is about the terminal record that follows.
`LoopSupervisor._deadline_beat_verdict_patch()` adds a `deadlineBeatVerdict`
status.json field -- `{"deadline": ..., "completeHonouredAt": ...}` -- to
exactly that write, IFF every task in the record is done
(`_review_ready_blockers` empty -- the check `_step_worker`'s `plan_complete`
claim uses; an unsettled petition alone does not hold it back) AND a `signal: "COMPLETE"` event was actually
recorded in `events.jsonl`. `state`/`verdict` stay `failed`/`unverified` --
the operator's ruling is that `verdict: verified` stays something only the
review hat can grant -- the marker exists so a human or a script can tell
"the clock beat the verdict" from "the work failed" without parsing the
free-text `reason`, the same precedent `_unconsumed_steering_patch` already
set for stranded steering. Computed from exactly one call site
(`_review_unjudged_at_budget_end`, stashed on
`self._deadline_beat_verdict_extra`), never unconditionally at the shared
tail exit (`_finish_tail_unverified()`) the way `_unconsumed_steering_patch`
is: a genuinely REJECTED last approach leaves the identical trace on disk
(completed tasks, a past COMPLETE signal, since `_archive_approach` copies
rather than resets) and must not be reported as an un-rendered verdict.

**Cure rounds belong to one approach (v0.36 requirement C.2).** A cure pass
is a round spent inside the approach it cures: `cure_pass_ceiling` bounds the
approach's own round count (review and the peer verdict gate share it), and a
freshly replanned approach starts at zero rather than inheriting the previous
one's spend. A rejection that restates the previous pass's wall (a same-set or
superset blocking set, or every previously targeted root reopened) is not
refused as "no progress": with rounds left it spends one round and cures, and
only a spent round count sends the approach to archive-and-replan or to the
operator.

**One rejection ladder serves review and the peer verdict gate (v0.36
requirement B).** `LoopSupervisor._run_rejection_ladder()` is the only code
that decides what a judge verdict does, `verified` or `rejected`, and
`ladder.decide()` (`src/ralphd/engine/ladder.py`) is the pure function it
asks. Both judges feed it the same facts -- the budget, the verdict, the
blocking findings, the stored waivers, the reviewer's `raise_operator_gate`,
the current approach's cure rounds -- and the first match wins, in this order:

1. **Budget spent** (iterations or time) -> the run holds `exhausted`
   (`exhaustedBudget` `iterations` or `time`), whatever the verdict was: a
   review or gate that returns `verified` after the deadline passed while it
   ran, or on the last charged iteration, holds too, and a resume with a
   top-up judges the approach again. No cure task is inserted and no round is
   counted.
2. **Verified** -> review's `verified` goes to the peer gate when it is on,
   otherwise the run finishes; the gate's `verified` finishes the run.
3. **Rejected, every blocking finding waived** -> treated as verified. A
   blocking finding is waived when its `clause` is bound by a stored waiver
   (`<run_root>/waivers/`); the rejection counts as verified when the judge
   raised at least one blocking finding and none outside the waived clauses,
   and then takes the same edge a `verified` verdict takes (the peer gate for
   review, success for the gate). An unwaived blocking finding goes on to the
   next step. Waivers cover findings, never a petition: while a petition put
   to the final review has no CONFIRMED/REFUTED ruling, the stored waivers are
   withheld for that verdict (event `rejection.waiver_withheld`) and the
   rejection climbs as an unwaived one (§4.3).
4. **Park in `awaiting_input`** when a blocking finding is `curable: false`
   (a rejection carrying no structured findings has nothing to cure and counts
   here too), when the reviewer set `raise_operator_gate`, or when the current
   approach's cure rounds are spent. The approach stays unarchived, no
   composite PRD is written and `inputQuestion.trigger` names which of
   `incurable`, `reviewer_escalation` or `cure_rounds_spent` held the run.
5. **Cure** otherwise (with `confirm_last_cure_pass` on, a cure from review or
   the peer gate at phase or final scope with exactly one round left of the
   live allowance after the shared usage first parks with `trigger:
   last_cure_pass`, after steps 1-4 have run, so none of their priorities
   moves; a mid-plan review and a run with `operator_input_needed_pause: false`
   are never intercepted): insert one cure task per blocking finding, count one
   round against the current approach (`curePasses` for review,
   `gateCurePasses` for the gate, one shared per-approach count) and go to the
   worker. With the opt-in `pre_review_gate_cmd` (v0.43 requirement A.3) a
   granted pass of the final review, a phase review or the peer gate runs the
   project's own strict gate once its cure tasks and their replacements have
   settled (`validated` in vigilant mode, `completed` otherwise; a reopened
   sweep and a retake are not waited for), at the top of the worker pass and
   so before a reopened sweep is selected and before a phase review or the
   confirmation review is dispatched. While the pass's record is open, no
   phase review or confirmation review is dispatched, and neither what the
   pass reopened (a sweep, a retake, an evidence record) nor any sweep task
   is selected. A cure that a replacement names in its `supersedes` (a
   failed cure a resolver replaced), or one that is `skipped`, is no longer
   waited for. A chain of replacements is followed through every link, a
   skipped or failed middle link included, so only its newest link is waited
   for; a forced split's children (`splitFrom`) carry their `superseded`
   parent's work and are waited for in its place. A cure left `failed` that nothing replaces never settles, and
   nothing forces the gate past it: the gate is not run, no confirmation
   review, phase review or held work is dispatched, and the pass exits in a
   dead-end park (`validation_exhausted` for a cure that ran out of validation
   attempts, `unreachable` otherwise) naming the unsettled tasks; like an
   unreachable plan, it is never reviewed. A surviving cure or replacement
   that still reads `pending` cannot move either when it depends, directly or
   through other tasks, on a `failed` or `skipped` task nothing replaces (a
   replacement waiting on a different cure of the pass that ran out of
   attempts, say): the park then names that dead task, not only the task
   waiting on it (`LoopSupervisor._pre_review_gate_progress`). A dead task
   whose validation-exhausted dead end is not detected yet still counts as
   able to move, since its ordinary handling may replace it. The dependencies
   are read as the dead-end detection reads them (`_deferral_graph_view`): an
   edge an `untilTasks` deferral added does not block while that deferral
   still has a release of its own (a `deferredUntil` bound or an `until.cmd`
   poll), so a dead task on such an edge parks nothing; the deferral wait
   releases the task and the gate runs once after it settles. A deferral that
   waits on the dead task alone keeps its edge, and the pass parks naming
   that task. The record stays open: once the plan is repaired
   (an accepted replacement validated in vigilant mode, completed otherwise)
   the gate runs before the confirmation, and a plan still stuck parks again
   (a fresh validation-exhausted cure first gets its ordinary dead-end
   handling and a replacement the gate waits for). That holds when the held
   work is itself blocked behind the failed cure (a reopened sweep that
   depends on it), and after an answer that left the plan as it was: the
   pass parks on the cure again; it is not replanned.
   It emits `pre_review_gate.passed` or
   `pre_review_gate.failed`, is no iteration and adds no cure-round charge (the
   granted pass was charged its round as before), ends with an abort like an
   iteration, recording no outcome and leaving the record `running`, and runs
   again on a resume that finds it running.
   The first failure of a pass (a non-zero exit or a timeout) inserts ONE repair task (`gate-repair-<passId>`, no review cure: it charges no cure pass and leaves the pass's cure lineage and counters unchanged) whose description carries the exit status and the last 4,000 characters of the output and asks the worker to make the gate pass; the record stays open (`repair`), so the hold stays. Once the worker completes the task the engine reruns the gate instead of verify, in either mode: exit 0 validates the task and passes the pass; anything else completes it with the failure in its notes and no validation retry. A failed rerun inserts and parks nothing, releases the hold and ends the record `failed`; the confirmation review's prompt then carries the gate's exit status and the last 4,000 characters of its output under `## Pre-review gate failed`. A repair task that is skipped or fails ends the episode on the first run's failure the same way. Each step writes the gate record before the plan, so a run stopped between any two writes resumes to the same end: the first failure records `repair` and `repairTaskId` before the task is inserted (a resumed run inserts a named task the plan lacks, and a record that names none while the plan already holds its pass's repair task takes that task over, so the gate never runs as a first run past it), and a rerun records its result (`rerunResult`) before the task's verdict and the record's end state are applied (a resumed run applies that recorded result and never runs the gate a third time). A
   mid-plan review's pass and a petition remedy never run it.

A gate rejection therefore never ends the run `failed` on the spot: with
rounds left it cures, with none left or an incurable finding it parks, and a
rejection nobody answers resolves through the unanswered outcome below. Nothing
else archives an approach -- the discretionary pre-archive gate, the
repeated-rejection-signature park and the one-re-park-per-ruling park of 0.35
no longer exist, so a recorded ruling is context for the judges, never a park
trigger and never a bound on the ladder.

With `operator_input_needed_pause: false` a park resolves at once with the
outcome an unanswered park takes (the input timeout firing at the moment of the
park; a bare `unpause` grants no such outcome, an `awaiting_input` run is
answered with `ralphctl answer`, §10.4): a reviewer
escalation over curable findings with rounds left cures now, and every other
park archives the approach and replans while an approach is left (the
outcomes table in §4.5, with `input.parked` and `input.timed_out` emitted). With none
left the run holds `exhausted` (`exhaustedBudget` `approaches`), resumable with
`ralphctl resume --approaches +N`.

**Stops that are not about findings heal themselves, fail, or are asked
(v0.36 requirement F; v0.41 A-C).** A stagnating approach or a broken task
graph is a dead end (§4.6): with `dead_end: resolve` (the default) it goes to
the resolver first, and a productive plan edit continues the same approach.
The run parks only when the resolver's `escalate` reply asks the operator --
the dead-end park (`inputQuestion.kind: "dead_end"`, `deadEndKind` naming the
kind, `no_selectable` and `stagnation` included), held until `ralphctl answer`,
an applied `amend --reopen` of a task it names, or `ralphctl abort`. Otherwise
the run goes on by itself, or ends with a named cause, as the rows below say.

| Trigger | What the engine does | Lands in |
|---|---|---|
| **No progress**: three consecutive worker iterations make no progress, on any approach, whether or not the approach gained commits (`approachProgressed` on the `log` event records it) | Once the resolver (under `dead_end: resolve`, once per episode, §4.6) neither repaired the plan nor escalated it, or straight away under `pause`: archives the approach (`approaches/NN/`) and replans on approach + 1 over the same workspace tree: `worker -> replan` on the `stagnation_exhausted` edge, then `planning`. A resolver `escalate` reply parks instead (above), with nothing archived | the next approach's `planning`; `awaiting_input` on an escalation |
| **No progress on a plan finished but for unsettled petitions** (v0.42 B.1): nothing is outstanding except `petitioned` tasks review has not ruled on (`_leftover_petitions`) | No archive, no replan and no resolver: the first no-progress pass routes to final review for a ruling (the `log` warning says "routing to review for a ruling rather than stagnating"), on the same approach; review cannot say VERIFIED without a disposition of every outstanding petition | `review` on the same approach |
| **No progress with no approach left** | The same archive, then `replan` finds `approach == max_approaches` | `exhausted`, `exhaustedBudget: approaches`, `verdict: null`; `ralphctl resume --approaches +N` continues at the replan |
| **A spend cap is spent** (§4.5): a hat is about to be dispatched whose own cap, its model's provider's cap or `total`'s has been reached | The hat is not dispatched. An overall cap, or a per-approach cap on the last approach, holds the run; a per-approach cap on any other approach archives it and replans on approach + 1, like a no-progress approach | `exhausted` with `exhaustedBudget: spend:<hat>`, `spend:<provider>`, `spend:total`, `spend:<hat>:approach` or `spend:<provider>:approach`, `verdict: null`; or the next approach's `planning` |
| **Exhausted forced split child**: a `superseded` parent's own split child spends its `progressBudget` | The doomed second split is not dispatched; the same archive-and-replan as a no-progress approach, at once, with no resolver dispatch | the next approach's `planning`, or `exhausted` with no approach left |
| **Same structural wall twice**: this approach stalled on the blocker signature the previous approach recorded (`blockerSignatures`), and another approach would still follow | Ends `failed` instead of spending an approach on the same wall; with no approach left the run holds `exhausted` instead | `failed` (a successor approach was left) or `exhausted` |
| **Dependency cycle** among actionable tasks, or an actionable task's `dependsOn` naming an id that is not in the plan (first graph fault on this approach) | An uncharged replan of the SAME approach, the way `empty_plan` is: `worker -> replan` on `unschedulable_task_graph`, `replan -> planning` on `graph_fault_excluded_from_charge`; the planning prompt names the offending edges and the tasks blocked behind them. `graphFaultApproaches` on status.json records the approach and a `graph_fault` event is emitted | `planning` on the same approach number, `health: degraded` |
| **Second graph fault on the same approach** | The run ends: `worker -> finishing` on `unschedulable_task_graph` | `failed`, `ending: unschedulable_task_graph`, `verdict: null`, `reason` naming the edges; resumable with `ralphctl resume` once the graph is repaired, at the point `_resume_point` computes |
| **Judge no-verdict** (the peer verdict gate or review produced no verdict), **an unreadable review verdict**, **an unusable review findings channel** -- each still standing after the first attempt and every `judge_retry_max` retry (`<hat>.retry`, `reason` the fault) | An infra fault under the unchanged outage budget (§8.4): the failed attempt is refunded, the engine waits out the escalating backoff (`health: degraded`, `infraWait`), and asks the same judge again over the SAME approach (`review -> review` on `review_judge_fault_retry`; the gate is re-dispatched as an ordinary first attempt). Nothing is archived or rejected and no `operator_escalation` is written; `review.contract_fault` / `<hat>.no_verdict` record the fault | `running` while the budget lasts; once it is spent (or no iteration budget or wall clock is left) `failed`, `verdict: unreviewed`, `reason` naming the judge and the outage, the recorded review verdict intact; resumable with `ralphctl resume` |
| **Rate-limit ceiling** (a rate-limit wait that would take the run's rate-limit waiting past `rate_limit_max_wait_s`) | The wait does not start; `rate_limit_ceiling_reached` is emitted and the notifier names the window's reset | `failed`, with the rate-limit-ceiling `ending` (§5.2's identifier table); `ralphctl resume <run> --rate-limit-wait +N` raises the ceiling and resumes |
| **Provider refusal** (a refused iteration, §8.2) | Not retried, the outage budget untouched; the provider-refusal event is emitted with the scrubbed provider message | `failed`, with the refusal `ending` (§5.2's identifier table); the `reason` names `PUT /config/llm` (fix the LLM profile or credentials) and `ralphctl resume` |
| **A secret in a commit** (the task-boundary or hook commit scan hits) | The assigned task is faulted and the run parks (§4.6) | `awaiting_input`, `inputQuestion.kind: secret` -- a non-findings park (the petition hold and the unchanged-review park, below, are the other two); `ralphctl answer <run> --secret-handled` |
| **A held petitioned task the prompt adjudication did not settle** (every actionable task waits only on unsettled `petitioned` tasks, directly or through a chain of dependents; the one episode returned no adjudication or left the hold unchanged, or there was no open petition to adjudicate) | The run parks; it does not route to the final review | `awaiting_input`, `inputQuestion.kind: petition_hold`, never expires; `ralphctl amend <run> --waive <task>`, `ralphctl amend <run> <task> --status validated\|skipped` or `ralphctl amend <run> <task> --reopen --file <ruling>`; the first two only record a ruling, so a bare `ralphctl answer <run>` follows them, while a reopen of a task the park holds releases the park itself and needs no `answer` (a reopen of any other task leaves it parked); `ralphctl abort <run>` ends the run `aborted` without any answer |
| **A final review that would judge a state a deferred VERIFIED already judged** (the review state key -- workspace HEAD plus the sorted `(task id, status, settled)` triples -- equals the one stored with the earlier VERIFIED that deferred to the worker), whatever blocks terminal success now: the key alone decides, and a blocker that went away outside the key (a steering message since consumed, a deferred redelivery drained, an origin marker cleared) is no exception | The review hat is not dispatched and the remembered VERIFIED is never taken in its place; the run parks | `awaiting_input`, `pauseReason: verified_unchanged`, `inputQuestion.kind: verified_unchanged`, never expires; change something (an `amend` ruling, a commit), then `ralphctl answer <run>`; an answer with nothing changed parks again |
| **A final peer verdict gate that would judge a state its own earlier usable verdict already judged** (the review state key equals the `gateJudged` key stored with that verdict), whatever the budget now allows: the key alone decides, and it is compared before the budget, so a cure-round top-up, an iteration budget lowered to what is already used or a passed deadline is no exception | The gate hat is not dispatched and no `exhausted` hold is taken; the run parks (an operator abort still ends the run) | `awaiting_input`, `pauseReason: verified_unchanged`, `inputQuestion.judge: verdict_gate`, never expires; change something (an `amend` ruling, a commit), then `ralphctl answer <run>`, which resumes at `verdict_gate`; an answer with nothing changed parks again |

None of the rows above the judge-fault row pauses the run, notifies, or writes an
`operator_escalation`; none of the judge, rate-limit or refusal rows pauses it
either. A run directory written by 0.35 that holds one of the pauses these rows
retired loads as `awaiting_input` (§5.2).

### 4.3 Sentinels and completion

Every worker/verify/review claim is a structured JSON contract
(task 116, task 118, task 119). The whole-plan completion claim was the one
exception -- a bare sentinel scanned from the final assistant text of the
iteration rather than from tool output, `<promise>COMPLETE</promise>` --
until v0.14 requirement O (#100, task 015) retired it: the literal marker,
and the paragraph in `worker.md` that named the signal in prose ("the
completion marker", so an agent explaining why it withheld it never had to
reproduce the literal), are both gone from the prompt. What replaced it is
below, folded into the SAME last-line JSON contract the per-task claim
already used.

**The worker's own per-task contract (task 116, #60 pillar 3, fact 9).**
`_step_worker` runs `engine.scheduler.select_next_task()` itself and writes
the pre-spawn `in-progress` claim before the subprocess even starts (§4.1) --
the agent no longer picks a task or edits `tasks.json` at all. Its last line
is parsed opportunistically as JSON and, if it carries a `verdict` key,
validated against `transitions.HAT_SCHEMAS["worker"]`: `{"verdict":
"complete", "task_id": ...}` for the task just assigned (a mismatched
`task_id` is a contract violation, never silently redirected -- a stray or
fabricated id must not claim a move the harness never assigned) moves it to
`awaiting-validation` under vigilant mode or `completed` otherwise, through
the SAME `_apply_reported_task_status` every other hat's reported move goes
through; `{"verdict": "unsatisfiable", "task_id": ..., "reason": ...}`
(requirement H, #63) marks it `skipped` with that reason recorded, routing to
a targeted replan of that one task while the approach continues; `{"verdict":
"no_verdict"}` (still working, or nothing assigned) applies nothing and the
worker loop simply continues. A last line that is not valid JSON, or valid
JSON with no `verdict` key, leaves this whole mechanism untouched.

**The worker's own whole-plan contract (v0.14 requirement O, #100, task 015).**
The SAME last line, when its `verdict` is `"plan_complete"`, is the
whole-plan sibling of the per-task claim above -- a name distinct from the
per-task `"complete"` so it can never read as a per-task claim. It is valid
only when `assigned_task_id` is `None`: the harness had nothing to assign
this iteration (`scheduler.select_next_task()` found no pickable task) --
a worker handed real work this iteration has no business claiming the
whole plan is done in the same breath; that claim belongs to `"complete"`
alone. `_apply_worker_plan_complete_report()` then cross-checks it against
`LoopSupervisor._review_ready_blockers(tasks_doc)` (PRD v0.42 requirement B.1,
below), the CURRENT predicate. It is not the retired marker's check: the
marker's own `honoured_complete` cross-check (below) read
`_outstanding_for_completion(tasks_doc)` directly, and that helper still
lists an unsettled `petitioned` task as outstanding. `_review_ready_blockers()`
is `_outstanding_for_completion` less those unsettled petitioned tasks, so a
plan whose only open items are unsettled petitions has outstanding tasks but no
review-ready blocker and no `plan_complete` contract error. Beyond that,
any task not `completed`/`skipped`/`validated` refuses the claim,
naming the outstanding tasks, except a task in
`state.TASK_COMPLETION_NONBLOCKING_STATUSES` (`awaiting-validation`, and a
`superseded` forced-split parent), the first not terminal and the second
terminal, which `task_blocks_completion()` never counts, and an unsettled `petitioned`
task, which sends the plan to final review instead; a settled `petitioned`
task (a run-scope CONFIRMED ruling, a waiver, an operator ruling) is excluded
by `_outstanding_for_completion` itself and blocks nothing. The claim is also refused while the gate of a plan phase
before the last is open (below). The worker prompt's completion passage names
the same three exceptions. The structural refusal (a task WAS assigned this iteration) still
reaches `enforce_contract`'s re-ask ladder like every other malformed claim,
so a badly-formed attempt is recoverable rather than reading as silent
no-progress; the retired marker's equivalent miss only ever logged a warning
and left the loop working.

**Task 003 (#166): one semantic refusal shape skips the ladder entirely.**
When `assigned_task_id` IS `None` (the structural check already passed) and
the reason `_outstanding_for_completion` is non-empty is `LoopSupervisor.
_unresolved_failures(tasks_doc)` itself non-empty -- nothing else in the plan
is actionable and at least one task is `failed` -- a `plan_complete` claim
refused for exactly that reason is checked and routed to `review` with
`blocked_with_failures` (§5.3's own guard 9 mechanism, reused rather than
duplicated) BEFORE `enforce_contract` is ever invoked, unless a task is blocked
behind a dead one (the exit towards review then hands the plan to dead-end
handling as `unreachable`, §4.6, and it is never reviewed): worker.md's two
honest resolutions (carve the residual into a new task, or relabel
`skipped`) are both already proven unavailable by the claim itself, so
re-asking the SAME worker to fix it is not a legitimate retry, only a
wasted one. Any other semantic refusal shape (an outstanding task that is
still `pending`/`in-progress`/`validation-failed` -- `_unresolved_failures`
returns `[]` the instant anything is actionable, and such a task is always
this iteration's `assigned_task_id` under `scheduler.select_next_task()`'s
own priority order, making the claim structurally invalid instead) reaches
the ordinary ladder exactly as before this task.

**Leftover petitions go to final review (PRD v0.42 requirement B.1).** An
unsettled `petitioned` task alone does not refuse a `plan_complete` claim: the
check uses `LoopSupervisor._review_ready_blockers(tasks_doc)`, which is
`_outstanding_for_completion` less the unsettled petitioned tasks, so the
claim is honoured (`verdict_ready`) and the plan goes to final review, the one
hat that can rule on a petition. The same predicate decides the `complete`
path and the stagnation guard: `_leftover_petitions(tasks_doc)` (nothing
actionable, no `failed` task, no earlier phase gate open, at least one
unsettled petitioned task) makes the first no-progress pass route to `review`
with `blocked_with_failures` instead of running the streak out and failing the
approach, provided no task is blocked behind a dead one (such a plan is an
`unreachable` dead end, §4.6, never reviewed). The review prompt lists each outstanding petition
(`_leftover_petitions_review_context`) and a `verified` verdict is refused on
review's own contract ladder unless `petition_adjudications` carries a
`CONFIRMED` or `REFUTED` entry for every one
(`transitions.review_petition_disposition_errors`, measured against the plan as
it stood before the verdict's own adjudications applied). The rule binds the
verdict the engine records, not only the reviewer's word: a `rejected` verdict
whose validated findings sidecar holds nothing blocking, which the engine would
otherwise recompute to `verified` (`review.verdict_recomputed`), is refused the
same way until every petition is ruled on, and an exhausted ladder leaves it
not VERIFIED. The early-verdict salvage is held to it too: a `record-verdict`
checkpoint carries no `petition_adjudications`, so while a petition is
outstanding a `verified` checkpoint is set aside
(`_decisive_review_checkpoint`, event `review.checkpoint_set_aside` naming the
obligations) and never concludes the run as a provisional VERIFIED -- a
timed-out attempt with budget left is asked again, and an interrupted review
with no budget left takes the unjudged hold. A `rejected` verdict with a
blocking finding, the mid-run adjudication episode and a phase-scoped review
are not gated.
The all-findings-waived path is held to it too: a `rejected` verdict whose
every blocking finding sits under a stored waiver, which the rejection ladder
takes as VERIFIED (`rejection.waived`), is refused on review's contract ladder
until every outstanding petition is ruled on
(`transitions.review_petition_disposition_errors` takes the run's waivers). A
ladder that runs out of re-asks with a petition still unruled does not let the
waiver conclude the run: the ladder ignores the waivers for that verdict
(event `rejection.waiver_withheld` naming the petitions) and climbs as for an
unwaived rejection. An operator `answer` that waives every blocking finding of
a final review (outcome `verified`) is refused, with the park left held, while
a petition is outstanding: a waiver of a finding is not a ruling on a petition
(`amend --waive|--status|--reopen` on the petitioned task settles it first).
"Outstanding" there means every petition the parked review was put and gave no
CONFIRMED/REFUTED entry, whatever its verdict said, as well as any outstanding
now. The park records them on `inputQuestion.unruledPetitions` (additive; absent
when the review ruled on all of them, and on a 0.41 park). Each one keeps holding
the answer while its task is still an unsettled `petitioned` task. A REFUTED
ruling with a `substance` remedy on one petition fails that task, so the plan no
longer reads as finished but for petitions; a `form` remedy leaves it `petitioned`
with a pending re-verification (A.7) that the worker loop runs before review is
asked again. The petitions the review left unruled still hold the answer.
The same holds for every later pass of that approach's final review, not only
an answer to its park: the obligations put to it are recorded in `status.json`
`finalReviewPetitions` (`{approach, obligations}`, additive; absent on a 0.41
run dir), and each stays outstanding while its task is still an unsettled
`petitioned` task. A pass that rules on one petition and then faults
(`review_judge_fault_retry`), or an engine restart before the retry, still
leaves the other outstanding: the retried pass is put it in its prompt, and
neither a `verified` reply nor a stored waiver of its findings concludes the
run VERIFIED without its ruling. A REFUTED ruling that fails the response
contract (a substance remedy with no `Cured when:` marker, no criteria after
it, or too many) settles nothing: its petition stays outstanding, its task
keeps its status and builds no remedy cure on that pass, and a retry after a
fault is still put it. A replanned approach starts with none
recorded.
Any other outstanding task (pending, in-progress, validation-failed, `failed`)
keeps the old refusal.

**A REFUTED petition with a `form` remedy is re-verified, not failed (PRD v0.43
requirement A.7).** Review REFUTING a matched, unsettled petition whose
`remedy_type` is `form` leaves the task `petitioned` and records a pending form
re-verification on it (`tasks[].formReverify`, persisted in `tasks.json`, event
`petition.form_reverify_recorded`). Every `_step_worker` pass runs it first
(`LoopSupervisor._reverify_pending_form_remedies`) -- before the petition hold
check, before any phase dispatch and before a task is selected -- as ONE
independent verify episode against the task's own `successCriteria` at the
current head, in a vigilant or a non-vigilant run and whatever the task's
earlier `validationAttempts` (it is not the ordinary attempt-exhaustion path).
Its prompt carries the remedy under `## Form remedy recorded by review` and says
the remedy is not a criterion. The verdict is the engine-only transition
`transitions.ENGINE_FORM_REVERIFY_EXITS`: a pass moves `petitioned -> validated`
and records the remedy as one residual debt row; a rejection moves it
`petitioned -> failed` with that verify's notes and no retry; a verify that
reaches no verdict (an infrastructure fault) leaves the record pending and it is
run again. Eligibility is checked again before the verdict is applied: a
settlement (waiver, CONFIRMED adjudication), a `validated` task that supersedes
the task, or an operator status ruling in between cancels the record
(`petition.form_reverify_cancelled`) and the newer decision stands; the same
cancellation is made when a VERIFIED verdict or a phase gate asks for the
blockers, so a stale record is never left persisted behind a success. Until the
verdict the task satisfies no dependency, and a VERIFIED review verdict (the
declared edge `form_reverify_pending_at_verified`) and a passing phase review
(`_phase_pass_blockers`) are held back. Every success edge asks the same
question: the early-verdict conclusion of a review cut short after its
`record-verdict` checkpoint (`_conclude_on_provisional_verdict`) cancels stale
records and defers on an eligible one over the same declared edge, and the peer
verdict gate's approval cancels a record a decision made stale while the gate
ran. A VERIFIED deferred for a pending re-verification also drops review's
early-verdict checkpoint, so a later review cut short cannot conclude the run on
a verdict given before the re-verification decided the task. The path is the same in a final review,
a phase review, the mid-run adjudication episode and the hold prompt; a
`substance` remedy is unchanged (the task fails, a cure is built). No hat may
report either move.

**A petition a validated task supersedes is skipped by the engine (PRD v0.42
requirement B.1).** The engine itself takes one of the two exits out of
`petitioned` that need no operator ruling (the other is the verdict on a pending
form re-verification, above): `petitioned -> skipped`
(`transitions.ENGINE_SUPERSESSION_EXITS`, legal only for the engine's own
`state.apply_petition_supersession`; a hat's report of the move stays refused)
when a `validated` task names the petitioned task in its `supersedes`. The
skipped task records that successor (`supersededBy`, and a `notes` line), every
other task whose `dependsOn` names it is re-pointed at the successor (the
successor itself just drops the edge), and the event
`task.petition_superseded` (`taskId`, `successor`, `redirected`) is emitted.
`LoopSupervisor._apply_petition_supersessions` runs it at the step boundaries
where operator rulings apply, so it is idempotent. Without a `validated`
successor (a pending, in-progress or failed one does not count) the skip is
refused (`state.petition_supersession_refusal`) and, unless a pending form
re-verification decides the task, only the operator exits apply: `amend
--waive`, `amend --status validated|skipped`, `amend --reopen`.

**A closed gate before the last phase refuses `plan_complete` (PRD v0.37
requirement B.6, #313).** On a plan with `phases`, `_apply_worker_plan_complete_report()`
also refuses the claim while the open phase (`state.earliest_open_phase_id`) is a
phase before the last, i.e. while any gate before the last phase is not `passed`,
exactly as it refuses one with an open task. The refusal message names the phase
(`plan phase '<id>'`) and reaches `enforce_contract`'s re-ask ladder like every
other semantic refusal. The `blocked_with_failures` route above, and the other
`worker -> review` edges the loop takes, instead dispatch that phase's review
(§4.2), on a plan with no blocked task. A
plan without `phases`, and a plan whose open phase is the last, are unaffected.

An accepted claim still emits `signal: "COMPLETE"` (surfaces and
`IterationResult.saw_complete` below both still read it) and ends the
worker loop into `review`, exactly as the retired marker did.

`IterationResult.saw_complete` (`engine/runner.py`, still matched against the
literal `<promise>COMPLETE</promise>` text) and `saw_verified` are both now
purely operator-facing diagnostics -- "mentioned but did not end with it"
(task 046, #55) for whichever of the two a reply's text happens to name,
regardless of phase. Neither drives a decision any more: the whole-plan
verdict above reads the JSON contract exclusively, exactly as review's own
decision already did before this task.

`verify`'s own claim is `{"task_id": ..., "verdict": "verified"|"rejected",
"reason": ...}` (`transitions.HAT_SCHEMAS["verify"]`), validated against the task
under verification by `_verify_task()` itself -- the harness applies the
resulting status, never the agent's own `tasks.json` write. A `verified`
verdict may carry a fourth, optional field, `notes` (v0.19 requirement A.2,
#154, task 005) -- an array the verifier uses to "verify with a note" a
clause met only in form rather than reject over it (`prompts/task-verify.md`);
`_verify_task` persists the list verbatim as the task's own `verifyNotes`
(§5.3) in the same write that sets `validated`, and appends it to the run's
debt ledger (below) in the same pass. Absent on an ordinary clean verdict. `review`'s own
claim is `{"verdict": "verified"|"rejected", "reason": ..., "findings_path":
...}` (`transitions.HAT_SCHEMAS["review"]`), read by `_review_verdict()` --
the harness decides `succeeded`/`verified` or archives the approach from this
payload alone, never from the retired `<promise>VERIFIED</promise>` sentinel.
There is a third case (GH #209 defect 2): a payload whose `verdict` claim the
contract ladder could never make readable archives nothing at all and holds
for an operator instead, and one tolerance sits on top of the enum --
`transitions.normalize_negative_verdict` rewrites a `verdict` of `fail`/
`failed` to `rejected` in place, one-directionally, before the ladder is
entered.

**A third, mid-run legal reply that never ends a run at all (task 014,
requirement F.1, #144).** Before the engine hands any task back to `verify`,
it runs at most one bounded, off-budget adjudication iteration on the
review hat's own model whenever a workspace impossibility petition is open
and unconfirmed (`_maybe_run_midrun_adjudication_episode`) -- its ONLY job is
to settle every open petition's `petition_adjudications` entry
(CONFIRMED/REFUTED, the same vocabulary an ordinary review answers with),
and its `verdict` field carries no terminal effect: no `_advance`, no
`_finish`, no approach scored. Because the ordinary `review` schema requires
`verdict` to be `"verified"`/`"rejected"` only, this call validates against
a separate, wider schema instead (`transitions.MIDRUN_REVIEW_SCHEMA`) that
adds the third legal value `"adjudicated"` -- naming exactly what a reply
with nothing terminal to claim is answering -- and also accepts `verdict`
being omitted entirely. `"adjudicated"` is illegal everywhere else: an
ordinary run-ending review that answers it is a contract
violation like any other malformed `verdict`.

`COMPLETE` is matched in `engine/runner.py` (`IterationResult.saw_complete`) as
before, but see the diagnostic-only demotion just above: the retired `VERIFIED`
sentinel is still matched too (`saw_verified`), for the same "mentioned but
did not end with it" operator diagnostic (task 046, #55) that runs for every
iteration regardless of phase -- both hats' own decisions read their JSON
contract exclusively. Each honoured claim emits a `signal` event. A `VERIFIED`
signal is refused while
operator steering is still unconsumed (§4.6). The reflect prompt no longer ends on a bare sentinel; its own `reflect`
contract claim (`{"report_written": ..., "suggestions_written": ...,
"notes": ...}`, `transitions.HAT_SCHEMAS["reflect"]`) is read by
`_reflect_verdict()` and checked ON TOP OF, never instead of,
`artifacts/reflection/report.md`'s own file-presence check -- both a
missing file and an absent/malformed/`report_written: false` contract are
recorded as a failed reflection (`_reflect_failure()`, task 121).

**A promise counts only as the last line, and only when the plan agrees.**
The rule the retired `<promise>COMPLETE</promise>` marker followed, and
which `"plan_complete"` above preserves in JSON form. Two rules, one
string-level and one semantic, and the second is the load-bearing one --
load-bearing enough that it survived the marker's own retirement unchanged,
just re-expressed as a contract cross-check instead of a warning-only miss.

1. **Last non-blank line, stripped, equal to the marker** --
   `runner.last_nonblank_line()`. A marker anywhere else in the message is
   **absent**, and the engine emits a `log` warning saying it was mentioned but
   not ended with, so failing closed never looks like an unexplained
   non-conclusion. This is deliberately not an "on its own line anywhere"
   (`MULTILINE ^…$`) match: an agent quoting the protocol in a fenced block, or
   echoing a `notes.md` section documenting it, legitimately puts the marker on a
   line of its own. `review.md`
   has no sentinel of its own to defend this way either: a malformed JSON
   payload simply is not the last line's valid JSON, so the same defence
   falls out of requiring the LAST line to parse as the contract, with no
   separate naming convention needed -- exactly the shape `"plan_complete"`
   now uses too, since it is JSON rather than a bare string.
2. **A COMPLETE is cross-checked against `tasks.json` before it is honoured.**
   The retired marker's `honoured_complete` read `_outstanding_for_completion()`,
   which lists every task that is not `completed`, `validated` or `skipped`
   (`state.TASK_COMPLETION_STATUSES`, `task_blocks_completion()`), apart from an
   `awaiting-validation` task and a `superseded` forced-split parent
   (`state.TASK_COMPLETION_NONBLOCKING_STATUSES`) and a settled `petitioned`
   task. The current `plan_complete` check reads `_review_ready_blockers()`
   instead, which is that list less the unsettled `petitioned` tasks (a plan
   holding only those goes to final review, which must rule on each); both run
   against the plan the worker loop has just re-read; if any exist the claim is refused,
   a `log` warning names the outstanding count and the first ids, and (for the
   retired marker) the loop kept working, or (for `"plan_complete"` today) the
   contract's re-ask ladder engages. This is strictly stronger than any string
   assertion because it does not depend on how the marker was formatted, and it
   is checked against the plan on disk rather than the agent's narration (§4.1's
   rule). An empty or unreadable plan is not refused — review is the gate there
   (§5.3).

Both rules exist because of a live near-miss, back when the claim was still the
bare marker: a worker that obeyed the contract
perfectly ended its reply with "36 tasks are still pending, so I will not emit
`<promise>COMPLETE</promise>`", the substring match read that explanation as the
signal, and the run left the worker loop with 36 tasks pending. Only the reviewer
rejecting the approach contained it; `saw_verified`, which makes a run terminal,
had the same defect with nothing behind it. The stagnation counter (§5.3)
therefore consults the **honoured** completion too: resetting it on the raw
marker would let an agent that emits COMPLETE every iteration while changing
nothing hold `stagnant` at zero forever, trading a false conclusion for an
endless loop.

### 4.4 Vigilant mode

Vigilant mode (`vigilant: true`) inserts an independent `verify` iteration per
completed task: after each worker iteration the supervisor relabels every task
still `completed` to `awaiting-validation`
(`_relabel_vigilant_claims()`) and runs one `verify` iteration for each task at
`awaiting-validation`, budget permitting.

The verified record is the task itself: `_verify_task()` writes `validated` to
`tasks.json`, never the agent, and there is no second file to keep in sync. A
per-process before/after diff of `tasks.json` cannot tell "still `completed`
because it was already verified" from "still `completed` because the previous
process was killed between the worker iteration and its verify iteration"; the
status on disk can, so a task left at `awaiting-validation` is verified by the
next process and a missed verification is never skipped forever. A run
directory that predates this may hold a `vigilant-verified.json`:
`RunDir.migrate_legacy_vigilant_verified()` folds it into task statuses (a
`completed` task it lists becomes `validated`, any other `completed` task
`awaiting-validation`) and deletes it. It is kept only when the fold is
uncertain: the fold fell back to an earlier approach's archived plan, or matched
none of its entries although `completed` tasks were there. The
`vigilant_verified_migration` event records which case it was, and nothing
writes the file again.

**A plan phase is due when all its tasks are terminal (PRD v0.37 requirement
B.4, #313).** On a phased plan `state.phase_is_due(data, phase_id)` is true when
the phase's gate is `closed` and every one of its tasks has a status in
`TASK_TERMINAL_STATUSES` (`validated`, `completed`, `failed`, `skipped`,
`petitioned`, `superseded`); `state.due_phase_id` names the open phase when it
is due. The rule reads the status vigilant mode leaves behind, so it holds in
both variants: with `vigilant: true` a finished task is `validated`, and a task
still `awaiting-validation` or `validation-failed` is not terminal, so a task
whose verify reached no verdict (#45) holds the gate closed until it is
re-verified; with vigilant off (the default) a finished task is `completed` and
the phase is due as soon as every task is. A phase whose tasks `failed`, were
`skipped` or `petitioned` is still due: the phase review judges the phase, and a
failed task does not reject it automatically. A phase whose gate is `reviewing`
or `passed`, a phase with no task, and an unphased plan are never due.

Task-failure bookkeeping, all in `_verify_task()`:

| condition | effect |
|---|---|
| `verdict: "verified"` reported (via the `verify` contract, task 118) | task status set to `validated`; `signal` event `taskVerified` |
| verdict miss (a verifier ran to completion with no valid `verify` contract payload for this task, or an explicit `rejected` verdict, and no error) | `validationAttempts` incremented; `status` forced to `validation-failed`; `validationNotes` taken from the payload's own `reason` when one was given, or a generic default naming the contract problem when the reply carried no valid payload at all |
| `validationAttempts` reaches `VALIDATION_ATTEMPT_LIMIT` (3) | `status` forced to `failed` **and** `failureKind` written as `validation-exhausted` (§5.3) — unless the contract declares a petition protocol (`petitions.contract_declares_petition_protocol`) and `petitions.file_exhaustion_petition` accepts the last-attempt handoff as a petition, in which case `status` becomes `petitioned` and the mid-run adjudication episode runs |
| task reaches verify already at `validationAttempts >= VALIDATION_ATTEMPT_LIMIT` | no verifier is dispatched; `status` forced to `failed` **and** `failureKind` written as `validation-exhausted`, and a `task.verify_skipped_exhausted` event is emitted; this path never files an exhaustion petition, even when the contract declares a petition protocol — the task never rests in `awaiting-validation`, so `_unresolved_failures` routes it to review rather than to the stagnation guard |
| the verify iteration reached **no verdict at all** — an in-band agent/provider error, the full `iteration_timeout_s`, the startup-window watchdog, or a signal (`error_message` / `timed_out` / `no_traffic_timeout` / `interrupted`) | retried up to `MAX_VERIFY_ERROR_RETRIES` (3) **without** consuming a validation attempt; if no attempt ever reaches a verdict, `status`, `validationAttempts` and `validationNotes` are left byte-for-byte as they were |
| no verify iteration ran at all (budget gone) | same: nothing observed, nothing recorded against the task |

The last two rows are the load-bearing ones (task 012, #45): absence of a
verdict is not a negative verdict, so neither an infrastructure fault nor one of
the engine's own timeouts/interrupts may be recorded as a failed validation, and
the note written on those paths says the verifier never reached a verdict rather
than claiming it reported nothing usable. The verify iteration's `meta.json` keeps the
distinction on disk: `verifyOutcome: "error"` means no verdict was reached,
`"fail"` means a verifier judged the criteria unmet (`verifiedTask`,
`verifyOutcome`).

Independently of vigilant mode, every worker pass fingerprints success criteria:
`_ensure_criteria_baseline()` stores a `criteriaFingerprint` (sha256 of
`successCriteria`) per task and `_check_criteria_edits()` compares it
afterwards. A rewrite is flagged unconditionally -- including at
`validationAttempts: 0` -- which sets the sticky
`criteriaEditedAfterValidationFailure` marker (never cleared) and restores
`successCriteria` from the task's recorded `criteriaOfRecord`; the restore
is witnessed with its own `task.criteria_edit_refused` event, and the
engine-authored blocking finding (`findings.flagged_criteria_findings`)
recurs on every later `review` pass until the task is resolved, alongside
the standing section naming flagged tasks and demanding an explicit
per-task pass/fail conclusion against the *current* criteria text. There
are exactly two legal ways to move a task's criteria forward, each of
which advances `criteriaFingerprint`/`criteriaOfRecord` atomically with the
replacement text so it is never mistaken for one of these unauthorized
rewrites: a judge-authored amendment on a CONFIRMED petition
(`_apply_criteria_amendments`), and an operator-issued steer `task-update`
naming `successCriteria` (`steer_task_update`, #132). Otherwise a worker
could dodge every automated check by moving the bar after failing it.

### 4.5 Budgets, deadlines and timeouts

| limit | field / constant | default | meaning |
|---|---|---|---|
| iteration budget | `iterations` | `25` | charged iterations the job may spend, across all approaches |
| approaches | `max_approaches` | `3` | how many times the job may start over |
| wall-clock deadline | `job_timeout_s` | `8h` | total run time available to the agent |
| per-iteration timeout | `iteration_timeout_s` | `45m` | one agent subprocess's ceiling |
| startup (no-traffic) window | `infra_startup_timeout_s` | `150s` | how long an iteration may run with zero observed LLM traffic |
| outage budget | `infra_outage_budget_s` | `4h` | cumulative backoff wait one outage episode may spend |
| reflect outage budget | `REFLECT_OUTAGE_BUDGET_S` | `300s` | the same, for the post-terminal reflect iteration |
| reflect's own timeout floor | `REFLECT_TAIL_TIMEOUT_S` | `600s` | requirement C (#72): a floor under reflect's ONE attempt, independent of how far past `job_timeout_s` the run already is -- see below |
| instant-failure fail-fast | `INSTANT_FAILURE_MAX_DURATION_S`, `MAX_CONSECUTIVE_INSTANT_FAILURES` | `5.0s`, `3` | a run of identical sub-5s zero-work failures aborts the job |
| no-progress guard | — | `3` | consecutive no-change worker iterations that abandon an approach |
| cure rounds | `cure_pass_ceiling` | `3` | cure rounds ONE approach may spend, review (`curePasses`) and the peer verdict gate (`gateCurePasses`) drawing on the same count; a new approach starts at zero |
| input timeout | `input_timeout_min` | `60` (minutes; `0` = never) | how long a run parked in `awaiting_input` waits for `ralphctl answer` before the engine acts as if the operator had answered (below) |

**The input timeout (v0.36 requirement E).** `input_timeout_min` defaults to 60
and is set in `~/.ralphd/config.yaml` (`ralphctl config set input_timeout_min
N`), per run by `ralphctl start --input-timeout N`, and live by `ralphctl budget
<run> --input-timeout N|+N`, which also writes the run's job.yaml so a resume
keeps it (a live change moves the `expiresAt` of a run already parked to its
`parkedAt` plus the new timeout). `0` means never: `expiresAt` is `null` and
the run waits for an answer for ever. The clock starts when the run enters
`awaiting_input`. `inputQuestion.expiresAt` is an absolute time on status.json,
so a fresh engine process over a parked run keeps the same `expiresAt`, stays
`awaiting_input`, and waits only for what is left of it (or takes the outcome at
once when it already passed). The run deadline is frozen for the whole park: the
time spent parked is credited back onto `deadlineAt` and published as
`pausedTotalS`, as an operator pause is. On expiry the engine acts as if the
operator had answered, accepting every finding and waiving none, and emits
`input.timed_out` (`outcome`, `judge`, `trigger`, `approach`, `expiresAt`):

| Park | Outcome (`outcome`) |
|---|---|
| `reviewer_escalation` or `last_cure_pass` (v0.43 A.8), cure rounds left on this approach, every blocking finding curable | no round is added; the run cures now from the remaining allowance on the same approach (`cure_now`) |
| `cure_rounds_spent` or `incurable`, an approach left (a reviewer escalation over a `curable: false` finding takes this row too: cure rounds cannot fix it) | archive the approach and replan the next one over the same tree (`next_approach`) |
| `cure_rounds_spent` or `incurable`, no approach left | `exhausted` with `exhaustedBudget: approaches` (`exhausted_approaches`), resumable with `ralphctl resume --approaches +N` |
| `secret` | never expires: `expiresAt` is `null` whatever the setting |
| `petition_hold` | never expires: `expiresAt` is `null` whatever the setting |
| `verified_unchanged` | never expires: `expiresAt` is `null` whatever the setting |

`inputQuestion.onTimeout` names the outcome the park will take. With
`--no-operator-input-needed-pause` (job.yaml `operator_input_needed_pause:
false`) the timeout fires at the moment of the park: the run never waits and
never leaves `running`, but it still emits `input.parked` (`timeoutAtPark:
true`, `expiresAt` equal to the park time) and then `input.timed_out` with the
same outcome table.

**Cure rounds are counted per approach (v0.36 requirement C.2).**
`cure_pass_ceiling` bounds the CURRENT approach's own round count -- the sum
of its `curePasses` and `gateCurePasses` entries, one count shared by review
and the peer verdict gate -- so an approach that replans starts back at zero
whatever an earlier approach spent. `ralphctl budget <run> --cure-passes +N`
adds N to the current approach's allowance only (recorded under
`cureRoundTopUps["<approach>"]`, disk-backed, so it survives a resume); a
later approach starts at `cure_pass_ceiling` again. A same-set or superset
(no-progress) rejection with rounds left spends one round and cures like any
other -- it never archives the approach directly; the round count is the only
bound. The run-wide `curePasses`/`gateCurePasses` totals stay readable on
`status.json` for display and gate nothing.

`budget_left()` is the single gate, evaluated at every turn of the loop:

```python
charged = (self.iterations_used - self._infra_refunded
          - self._steer_refunded - self._adjudication_refunded)
return (charged < self.cfg.iterations
        and time.monotonic() < self.deadline
        and self._abort_reason is None)
```

Raw attempts always increase — every attempt gets its own iteration number and
directory — but three kinds are refunded and never charged: an attempt retried
after a fault `classify_fault()` scored as `infra`, an off-budget midrun
adjudication episode (`_maybe_run_midrun_adjudication_episode()`, task 014,
requirement F.1, #144 — settling an open workspace-impossibility petition; v0.24
task 015, requirement E.1, #169 renamed this bucket's `"grace"` predecessor,
the retired off-budget grace review, to `"adjudication"` and kept its one
distinguishing behaviour, see below), and the `steer` hat's own iteration (task
014, requirement J, #98 — "an operator message must not cost the run a work
iteration"). `status.json`'s `iterationsUsed` publishes raw attempts minus
infra AND steer refunds (an adjudication refund is deliberately not subtracted
from it — it stays visible as a used iteration, see below), so a refund an
operator was shown is never quietly re-charged. All three counters are
persisted as `iterationsRefunded` and seeded back on the next engine process
(§8.4), so none is lost across a resume, either.

The per-iteration timeout is clamped by what is left of the deadline:

```python
timeout = min(self.cfg.iteration_timeout_s,
              max(self.REFLECT_TAIL_TIMEOUT_S if phase == "reflect" else 60,
                  int(self.deadline - time.monotonic())))
startup_timeout_s = (min(self.cfg.infra_startup_timeout_s, timeout)
                     if phase in self.INFRA_RETRY_PHASES else None)
```

**`reflect`'s own attempt does not inherit the plain 60s floor once the job's
deadline has already passed** (requirement C, #72). `reflect` (PRD req 24)
runs strictly after `_run_job_core()` has already settled the job's fate, so
by the time it gets its one attempt `self.deadline` is ordinarily already
behind `time.monotonic()` -- and the plain formula floors every phase at
60s regardless of how far past the deadline the run is. Sixty seconds is not
enough for a real post-mortem write: `selfdev-v09-fsm-loop` lost its
reflection entirely this way (iterations 183/184/185, a 2m01s window,
`artifacts/reflection/FAILED.md` and nothing else). `REFLECT_TAIL_TIMEOUT_S`
(600s) is the floor for reflect specifically instead of 60 -- still capped by
`cfg.iteration_timeout_s`, and `_run_reflection()` runs this exactly once per
process, so the worst-case extra wall time this adds to a run, ever, is
`min(cfg.iteration_timeout_s, 600)` seconds. `job_timeout_s`'s own meaning
("wall-clock limit for the whole job") and `self.deadline`/`deadlineAt` are
unchanged by this -- only the one floor reflect's attempt is measured
against moved.

The startup watchdog exists because a hang with *nothing* coming back — a DNS or
gateway glitch the agent process blocks on internally — otherwise consumes the
full 45-minute iteration timeout before dying. It fires on the absence of any
parseable agent event, kills the process group, and reports `no_traffic_timeout`
distinctly from a real timeout, across all five phases (`INFRA_RETRY_PHASES`).

**An outage must not eat the job's working time.** The deadline exists twice, as a
monotonic `self.deadline` and its published wall-clock twin `deadlineAt`, and
`_account_infra_wait()` pushes *both* out by exactly the seconds spent in each
infra backoff wait, adds them to `infraWaitTotalS` and emits a `deadline_extended`
event so the adjustment is auditable rather than silent. `infraWaitTotalS` is
re-read from `status.json` at startup, so it survives a resume. Without it a
four-hour outage would silently consume half an eight-hour job.

**A rate-limit wait must not eat it either.** While the loop waits for a
subscription's rate-limit window to reset (§8.4), `_account_rate_limit_wait()`
extends the same two deadlines through the same `_extend_deadline_by()` by
exactly the seconds waited, adds them to its own total `rateLimitWaitTotalS`
(never to `infraWaitTotalS`; also re-read from `status.json` at startup) and
emits `deadline_extended` with reason `"rate limit wait"`. The rate-limited
attempt is refunded, so the wait costs neither an iteration nor working time.

`set_iteration_budget()` tops the budget up in flight, rebinding `cfg.iterations`
and rewriting `iterationsBudget`; because `budget_left()` re-reads the field every
turn the new budget applies at the next iteration boundary, with no container
restart and no re-read of the read-only `job.yaml`. A budget can only be raised to
the current usage or above, and the change is recorded as a `budget_changed` event.

**When a budget runs out, the run holds in `exhausted` and names the budget
(v0.36 requirement G).**
Spending the iteration budget, the job deadline or the approach budget moves the
run to the non-terminal `exhausted` state (§5.2) with `verdict: null`, a
`reason` that opens `exhausted: <budget> n/m`, and `exhaustedBudget` set to
`iterations`, `time` or `approaches` respectively (a spent spend cap holds the
same way with a `spend:` reason, below). The plain out-of-budget shape
(`_finish_tail_unverified`'s `self._budget_exhausted_tail`, set by every
`if not self.budget_left(): return ("tail",)` guard that is not already a
review-specific hold) calls `_finish_exhausted()` with `iterations` when the
charged iterations reached `cfg.iterations` and `time` otherwise; a replan with
no approach left (`_step_replan`, `budget_or_approach_exhausted`) sets
`self._approaches_exhausted_tail` and holds with `approaches`. The hold is
written by that one path (`_finish_exhausted()` -> `_finish()`): no `endedAt`,
no `pendingTerminalState`, no reflect iteration and no `on_complete_cmd`, since
the run has not ended; the `state` event carries `exhaustedBudget`.

`ralphctl resume <run>` leaves `exhausted` only with a top-up of the budget it
names: `--iterations +N` for `iterations`, `--timeout +N` for `time`,
`--approaches +N` for `approaches`. A resume without it is refused (exit `2`)
with a message naming the budget and the exact command, for example
`exhausted: approaches 3/3 — ralphctl resume <run> --approaches +1`; any other
top-up passed alongside (`--iterations +5` on an approaches hold) is still
written to `job.yaml`, so the next resume needs only the named one. The resumed
engine continues where the run held: for `iterations` and `time` at the step it
held at (`_resume_point` over the run directory, a fresh window), for
`approaches` at the replan on the next approach number (`_resume_point` returns
`replan` when the previous episode held with `exhaustedBudget: approaches`).
`ralphctl status`, `ralphctl runs` and the hub show the state as
`exhausted (<budget>)`; the hub offers no top-up control, that stays on the CLI.
A run directory written by 0.35 that held at the deadline loads as `exhausted`
(§5.2).

**A spent spend cap holds the run `exhausted` too, with a reason that names the
cap (v0.39, #321).** A job's `spend_caps` (`job.yaml`, §8.6) are checked
before EVERY dispatch, at the one call every hat goes through
(`LoopSupervisor.run_iteration`, via `_enforce_spend_caps`): the hat about to
run is held against its own caps and `total`'s, overall first and then per
approach, against the counters `status.json`'s `spend` key holds. A cap is spent
once its counter has reached it, and a spent cap means the hat is not
dispatched -- nothing is written for the refused iteration. A run with no caps
returns at once and writes nothing.

"Every dispatch" is every model-bearing call a hat makes, with no hat exempt:
the first attempt of an iteration, each internal retry of it (the infra-fault
backoff retry, the rate-limit wait and re-run, the provider-refusal re-run:
the check runs again before each runner starts, and again right after a paid
failed attempt, so a retry the failed attempt's own cost made unaffordable is
neither backed off for nor dispatched; that check comes ahead of every infra
stop the same attempt may also reach -- the explicit retry limit, the outage
budget, the broken-environment carve-out -- and ahead of handing a paid
instant failure back to the phase's own retry, so a cap that attempt spent
ends the run `exhausted` with its spend reason, or archives the approach and
replans, never as an infra abort), and the uncounted side channels, the
router's call and the contract re-ask (`_run_side_call`). A side call is held
to the cap of the hat it belongs to (`router`, or the hat whose payload is
being repaired) and of `total`, runs under the same live cap watch, and its
cost is counted into that hat's and the total's spend counters (the
`"router"` hat's bucket for a router call), at both levels. It is still no work iteration: no
iteration slot is charged and `iterations_used` does not move. A side call a
cap interrupts has its answer discarded, and the run takes the spent cap's
outcome below. What follows depends on the cap:

| cap spent | what the engine does | `exhaustedBudget` |
|---|---|---|
| **overall**, on a hat | the run holds `exhausted` exactly as the iteration budget holds it (`_finish_exhausted`) | `spend:<hat>` |
| **overall**, on a provider (v0.40, #325) | the same | `spend:<provider>` (`spend:aigw-openai`) |
| **overall**, on `total` | the same | `spend:total` |
| **per approach**, not the last approach | the approach is archived (`approaches/NN/`) and the run replans as approach + 1 through the same `stagnation_exhausted` edge into `replan` a stalled approach takes (`replan -> planning` follows), from whichever step was about to dispatch: `planning`, `worker`, `review` and the peer verdict gate declare that edge themselves, and `steer`, the peer plan review and `verify` carry it as an engine-only edge (`transitions.ENGINE_EDGES`, never offered to a hat or the router). The next approach's per-approach counters start at zero while the overall counters carry on | none, the run goes on |
| **per approach**, last approach (`approach == max_approaches`) | the run holds `exhausted` | `spend:<hat>:approach` (`spend:total:approach` for `total`, and `spend:<provider>:approach` for a provider) |

**The provider check (v0.40, #325).** A provider cap (`spend_caps` key a provider
name, §6.2) is checked at the same boundary as the hat caps, against the provider
counters (`spend.providers`, §8.6). The provider checked is that of the model ref about to
be dispatched: the ref the dispatch itself resolves (`_dispatch_bundle`, so the tier leaf
of a tiered hat), or, for a side call, the model the call actually runs on
(`_run_side_call`'s `model_for(model_hat)`, the same ref its runner receives): the
router's model for a router call, and the model of the hat that owns the contract
for a contract re-ask, which can sit on another provider than the router. The
check, the live cap watch and the cost counted afterwards all use that one provider,
and none of it changes where the call is dispatched. A hat whose model moves to
another provider in `job.yaml` and is resumed counts its next iteration under the new
provider; its earlier spend stays with the old one. When more than one spent cap blocks
a dispatch, the cap reported is chosen in a fixed order: overall before per-approach,
then, within a level, the hat's own cap, then the provider's, then `total`'s. A provider cap
acts exactly as a hat cap does: an overall one holds the run `exhausted` with
`spend:<provider>`, no hat on that provider is dispatched after it while a hat on
another provider keeps running until then, and a per-approach one archives a non-last
approach and replans (the next approach's provider counter starting at zero while the
overall one carries on), or holds the run `exhausted` with `spend:<provider>:approach`
on the last approach. The `spend.exhausted` event's `hat` field names the provider.

The hold's `reason` opens `exhausted: spend:<hat>` (`spend:<provider>` for a provider
cap) and names the level, the hat or provider, the spend and the cap; `ralphctl status`
shows `exhausted (spend:<hat>)` (`exhausted (spend:<provider>)`). A
`resume` without lifting the spent cap is refused (exit `2`): `resume` compares
the `spend_caps` in the run's `job.yaml` with the counters in `status.json` and,
while any cap (either level; the per-approach caps against the current
approach's counters) is still spent, names each such cap with its spend and the
`ralphctl budget <run> --spend` / `--spend-approach` command that lifts it. Once
a top-up lifts every cap above its spend, a plain `resume` is accepted and the
capped hat is dispatched again (§10.4). Every refused dispatch emits one `spend.exhausted` event (§5.4)
carrying the capped `hat` (a hat name, a provider name or `total`; `kind: provider`
for a provider cap), the `level` (`overall` or
`per_approach`), the `cap`, the `spend` and the `action`: `replan` for the
per-approach case on a non-last approach, `exhausted` for the other three.
Before a cap is spent it warns: the first time a cap's spend reaches 80 % of it
(checked after every counted iteration, and on every folded message of a live
iteration on a capped hat) the engine emits `spend.warning` (§5.4) with the
capped `hat`, the `level`, the `approach`, the `cap`, the `spend` and the
`threshold` (`0.8`). It fires once per cap: once for an overall cap, and once
per approach for a per-approach cap, whose counters restart with each approach.
The marks are kept in `status.json` (`spendWarned`, written only after a
warning), so a resumed run does not warn again; a cap raised by `budget
--spend` is a new cap and warns again at its own 80 %. Two further events, both
of the capped hat's own cap, are `spend.interrupted` (a live iteration crossed a
cap) and `spend.unpriced` (an unpriced iteration was counted at the
family rate), both described below. The engine itself POSTs `spend.warning` and
`spend.exhausted` to the configured `notifier_url`, through the same
`send_notification` the `notify` hat tool uses (a `{"text": ...}` JSON body,
one `notification.sent` or `notification.failed` event per send, §5.4); the text
names the capped hat (or the run total), the spend, the cap and, for an
exhaustion, the `action`. With no `notifier_url` no request is made and the run
carries on; a failed send is recorded and never stops the run. A run with no
caps emits and sends none of it. Reflection is a dispatch like any other and takes the same outcome
rules (below), even though the job has already settled its own outcome before it
runs: a spent cap on `reflect` or `total` refuses the reflection (recorded as
`reflect_skipped` with `attempted: false` and the spend cap as its reason, and no
`FAILED.md`), a live spend interrupt that stops it mid-attempt is recorded the
same way with `attempted: true` (the interrupted attempt is the engine's own
kill, not a reflection failure, so no `FAILED.md` and no contract re-ask), and a
reflection attempt that failed on its own before a spent cap refused its retry
or re-ask keeps its ordinary failure record (`ok: false`, `FAILED.md`). In every
case the cap's action then replaces the settled outcome -- the run
holds `exhausted` with `spend:<hat>`, `spend:<provider>`, `spend:total`, `spend:<hat>:approach` or `spend:<provider>:approach` (an
overall cap, or a per-approach cap on the last approach), or archives the
approach and replans (a per-approach cap on any other approach, after which the
job loop runs again and the new approach is reflected on within its own
counters). A refused reflection is never read as a success that merely skipped
its post-mortem. An operator abort keeps its veto over a spent reflect cap.

Spend against caps is shown on four surfaces, all shaped by one function
(`engine/spend_caps.py`), so the figures agree. `ralphctl status` prints a
`spend caps:` block with one line per capped hat, then one per capped
provider, then `total`, e.g.
`review  $38.10 / $150 overall · $12.40 / $50 this approach` (spend / cap; a
level with no cap is left out). The provider lines name the hats whose models
run on each provider: `aigw-openai (worker, verify, review)  $21.40 / $100 overall`.
`status --json` and `GET /status` carry the same figures as `spendCaps`, one
`{hat, kind, notional, label, overall, perApproach, line}` entry per capped key,
each level `{cap, spend, source}` or `null`. `hat` is the cap's key and `kind`
says what it is: `hat`, `provider` or `total`; a `kind: provider` entry also has
`hats` (the hats whose models run on it) and `inert`. A hat whose
route bills nothing per token counts its list-equivalent price, so its line
ends `(notional, list-equivalent)` and its entry has `notional: true`; `total`
is notional when any hat is, and a provider when any of its hats is. A provider
cap no model of the lineup runs on (accepted from the registry or a template)
is inert: its line ends `(unused, inert cap)` and its entry has `inert: true`.
`ralphctl cost` prints a `spend caps:` group with each cap beside its spend,
overall and then per approach, with provider rows named with their hats
(`spendCaps` entries `{hat, kind, notional, label, overall, approaches}` in
`--json`). A run with no caps prints none of it and carries no `spendCaps` key.
The `spend.warning`, `spend.exhausted` and `spend.interrupted` events of a
provider cap carry `kind: provider` and the cap's key, the provider name, in
`hat` (a hat's or `total`'s events keep their 0.39 fields), and the configured
notifier receives the warning and the exhaustion as it does a hat's.
`spend.unpriced` is an iteration's event, not a cap's: its `hat` stays the hat
that ran, and when the model's provider carries a cap it adds `kind: provider`
and the provider name in `provider`, its `counted` being the amount added to
that provider's overall and per-approach counters.

An iteration that comes back **unpriced** on a capped hat -- tokens billed that
nothing priced (`state` marks it: `costPriced: false`, an implausible zero quote,
`listEquivalentUnpricedTokens`, or a subscription iteration with no
list-equivalent figure) -- is never counted as $0. It counts at the dearer of its
own recorded spend and its tokens at the highest rate the pricing chain knows
for the model's family (`PricingChain.family_rate`: the family is the vendor
token of the aliased model id, a rate's height is its output then input price, and a
family the chain does not know falls back to the highest rate it holds), and the
engine emits `spend.unpriced` with the `hat`, the `model` and the `rate` used. A
`total` cap counts every hat this way. A route the operator declared `free:` is
priced at $0 by declaration.

**A live iteration that crosses a cap is interrupted (iteration lifecycle).** The
check before a dispatch (above) cannot see money an iteration spends while it
runs, so each runner also holds a live iteration to its hat's caps. The engine
hands the runner a `SpendWatch` -- the caps the hat is subject to (its own and
`total`'s, at both levels), the counters before the iteration (overall, and the
current approach's) and the run's event writer -- only for a hat that carries a
cap; any other iteration, and every iteration of a run with no caps, runs
exactly as before. A cap on a **provider** (v0.40) is one of the caps the hat is
subject to: the watch carries the provider of the model ref the iteration runs
on (the tier leaf for a tiered hat), so a cap on that provider alone, with no hat
cap and no `total` cap, is enough for the engine to hand the runner a watch, and
the watch holds the iteration to it with the provider's own counter (overall, and
the current approach's) as the prior spend. A cap on any other provider never
applies to it, and a provider whose name is a hat name or `total` is no provider
key: its counter never stands in for that hat's or the run total's. After each
assistant message the runner folds into the iteration's usage, it adds the
**running cost** to each capped key's own prior spend -- the hat's counter for
the hat's cap, the provider's counter for the provider's cap, the run total for
`total`'s -- and compares each sum with its cap, overall before per-approach, within a level the
hat's own, then the provider's, then `total`'s; a cap is crossed once the sum
reaches it, the same rule as the dispatch check. The first message that does so ends the iteration through the
`iteration_timeout_s` kill path: the runner stops reading its stream (no later
message is folded), `SIGINT`s the agent's process group, waits the shutdown grace
and `SIGKILL`s what is left, and the result carries the timeout verdict (`timedOut`) with a non-zero exit
code and no reply text, so a completion claim (`verdict` line, whole-plan marker)
the iteration streamed is never read. The files the agent wrote stay in the
workspace, and the iteration is a recorded failure like any timeout (its
`meta.json` also carries `spendInterrupted: true`), charged and never classified
`infra`, even when the runner reported its cost with no token counts (§8.2's
`produced_traffic`). The runner emits
`spend.interrupted` (§5.4) with the capped `hat` (a hat name, a provider name or `total`), the
`level`, the `cap`, the `spend` (the capped key's prior spend plus the running cost at the crossing) and the
`overshoot` (`spend - cap`). The provider interrupt discards the claim the
iteration streamed and keeps its workspace edits like any other, and rule B.2 for
that provider (`spend:<provider>`, `spend:<provider>:approach`) then applies at
the next boundary. Rule B.2 applies unchanged at the next
boundary: the iteration's cost is counted, the dispatch check finds the cap
spent, and the run ends `exhausted` (an overall cap, or a per-approach cap on the
last approach) or archives the approach and replans (a per-approach cap on any
other approach). For the post-terminal `reflect` iteration the boundary is the
one right after it (no dispatch follows): an interrupted reflection, or one that
overshot a cap on `reflect` or `total`, applies those rules in place of the
outcome the job had settled, never promoting that outcome (`succeeded`,
`failed`) as if nothing had happened; the same holds when a spent cap refuses
one of the reflection's own internal retries or contract re-asks. An interrupted
reflection records `reflect: {ok: null, attempted: true, skipped}` naming the
cap, never `ok: false` or `FAILED.md`; if the counted cost turns out to leave
every cap unspent at that boundary, the record stays the same (naming "a spend
cap") and the settled outcome stands. How the running cost is measured differs per runner, because
each one's cost arrives differently:

| runner | running cost after a message |
|---|---|
| `pi` (`PiRunner`) | the cost the iteration has folded so far: the price the gateway quoted on each `message_end` (`costUSD`), or the host-side derivation from that message's tokens when it quoted none (`costDerivedUSD`) |
| `codex` (`CodexRunner`) | the same fold: a model with a rate in the operator's `pricing:` map adds its derived price to `costUSD`, a model only a built-in table prices adds to `costDerivedUSD`; a `free:` route adds $0 |
| `claude-code` (`ClaudeCodeRunner`) | on the subscription route, the cost the iteration has folded, which is $0 until the end: the SDK's list price (`listEquivalentUSD`) arrives only once, in the final result, and the boundary counts it, so no rate table is consulted mid-stream and a subscription call is never cut off on an estimate (the loop gives the runner its rate source only as `endpoint_pricing`); on a model the profile's `anthropic_compatible` block maps (E.6), the same fold as `codex`: the operator's `pricing:` rate for the ralphd ref on each message, or, for a ref the operator does not price, the tokens so far at the chain's rate for that ref (the highest rate of its family when the chain has none for that id) |

A run whose hat has no cap, a stream that never reaches its cap, and a model the
chain cannot price at all (a running cost of $0 until the boundary) change
nothing about the iteration. The structural tails that are not a
budget (a repeated blocker signature, the
contract-violation-once-budget-is-also-gone branch) never set the flag and
still fail. A judge verdict that arrives after the budget ran out -- the
deadline passed while review or the peer gate was in flight, or that iteration
was the last one charged -- holds `exhausted` too, `verified` or `rejected`
alike: budget spent is the rejection ladder's first step (§4.2).

**A worker's optional `progress` claim is corroborated against the workspace tree,
not merely logged (PRD requirement A.2, #156, task 012).** Alongside
`verdict: "no_verdict"` a worker may report `progress: {"summary": ..., "evidence":
[{"kind": "commit"|"file"|"external", "ref": ...}, ...]}` (task 011, requirement
A.1); the engine takes a content-hash fingerprint of the workspace tree
(`LoopSupervisor._workspace_fingerprint()`) immediately before the worker's
subprocess starts and again immediately after it returns -- the same before/after
bracketing `_workspace_head_sha()` already uses for the git-HEAD no-progress
witness (§5.3), but over file CONTENT rather than a commit sha, so it works
unchanged in a workspace with no `.git` at all. The fingerprint lists tracked and
untracked-but-not-ignored files (`git ls-files -z --cached --others
--exclude-standard`, falling back to a plain recursive walk when there is no git
repository to ask) and hashes each file's bytes (`sha256`); `_progress_claim_delta_size()`
counts how many paths differ between the two snapshots -- added, removed or
content-changed each count once.

`commit`/`file` evidence is corroborated **iff** that count is nonzero -- the tree
actually moved. `external` evidence (a claim about something outside the tree: a
dashboard watched, a manual reproduction) is honoured at face value **once
consecutively**: `LoopSupervisor._progress_external_streak` counts consecutive
iterations, on the same task, whose claim was external-only with zero tree delta,
and only the first such claim in a run of them is corroborated -- the second
consecutive one is not. The streak resets the moment the assigned task changes,
a real tree delta lands, or the claim carries `commit`/`file` evidence instead.
Every accepted claim records a `progress_claim` event (§5.4) carrying `taskId`,
`corroborated` and `deltaSize` -- `_apply_worker_progress_report()`'s own record,
consumed by the per-task progress budget (`progressBudget`, §5.2) that reads `corroborated` for
something beyond the record, and -- PRD v0.29 requirement A.1-A.4, #279, task
001 -- by the no-progress witness formula itself: call an iteration a
**re-poll** when it ends `no_verdict` with a `progress_claim` reading
`corroborated: false` and `deltaSize: 0` (mutually exclusive with a
corroborated claim by construction, since `corroborated` is `False` only when
the tree did not move). Witness (d) -- `tool_activity` (§4.4's four-witness
formula) -- no longer fires on a re-poll's own tool calls, however many: a
worker that spends a whole re-poll reading a long-running wait's status (a
CI lane, a background job) now increments the no-progress counter like any
other no-progress iteration instead of resetting it on tool calls alone,
which is what let selfdev-v028's own #279 run 71 one-minute re-polls on one
task without ever counting one as stagnant. The FIRST re-poll of a run of
them is still counted by the ordinary formula; the SECOND and every later
CONSECUTIVE one on the SAME task instead backs the task off --
`LoopSupervisor._apply_engine_repoll_backoff` defers it back to `pending`
with `deferredUntil`/`deferredReason` (capped at the job's own `deadlineAt`,
like every other deferral) and emits `task.repoll_backoff` (§5.4), `continue`ing
the worker loop before the no-progress counter or the `tasks.json` before/after
diff is ever touched for that pass -- the same carve-out shape the petition-
hold and infra/signal re-ask branches already use. The backoff doubles each
consecutive re-poll, capped at 30 minutes: count `2` -> 600s, `3` -> 1200s,
`4` and later -> 1800s. A corroborated claim on the task, at any point,
resets the consecutive-re-poll count to `0`, so the next re-poll after it is
treated as the first of a fresh run and does not back off.

A worker's `verdict: "deferred"` report carries `until` in one of two shapes. The
0.40 shape is an ISO-8601 string: it is stored as the task's `deferredUntil`
deadline and nothing else. The condition shape (#329) is an object
`{cmd, pollEvery, max}`, optionally with the time key `deferredUntil` beside it.
Lint, through the contract ladder: `cmd` a non-empty string, `pollEvery` at
least 30 s (seconds, or `"30s"`/`"5m"`/`"2h"`), at least one of `max` and
`deferredUntil`, and the earlier of the two no later than the job deadline. A
duration is read as the decimal it is written as (a JSON number as its shortest
repr) and its unit is applied in exact rational arithmetic, never through a
binary float, so `"0.600000075m"` is exactly 36000004.5 µs; a value that is not
a finite positive number is refused. One
`tasks.json` write returns the task to `pending` and records `deferredReason`,
`deferredUntil` (the release deadline: `pollStartedAt + max`, or the earlier of
that and the report's `deferredUntil`; it is what keeps the scheduler from
offering the task) and `deferredCondition`: `cmd`, `pollEvery`, `max` (each
duration in seconds, its nearest float), `pollEveryUs` (the cadence exactly, in
microseconds, as a decimal string such as `"36000004.5"`), `pollStartedAt`, the
absolute `deadlineAt` and `pollCount` (starting at `0`). A
deferral on a condition spends no progress budget, tier, verify, strike or
no-progress count, exactly like a time deferral.

The engine polls a condition itself (#329), not through a hat. A poll runs
`/bin/sh -c cmd` once as the worker's uid, in the workspace, with the worker's
scrubbed environment (the control-plane variables removed), in its own session,
bounded to `min(pollEvery, 60 s)`; a poll that runs longer has its whole process
group killed and counts as not met. Polls fall on the grid `pollStartedAt +
k * pollEvery`, so a late or overrunning poll never moves the next one: after a
poll that does not release, `nextPollAt` is the first grid slot strictly after
its recorded `lastPollAt`, at the whole-microsecond resolution both are
persisted and compared at. Slot `k` is the exact absolute moment
`pollStartedAt + k * pollEvery` (the accepted cadence exactly, a
sub-microsecond fraction included: `pollEveryUs`, or a record without it
`pollEvery` read as the decimal it was written as) rounded once, half to even, to the
microsecond, never `k` times a pre-rounded cadence and never a rounded offset
added to the start, so the grid does not drift and a slot is the moment the due
check compares: a poll on its own slot of a 30.1 s grid at +30.1 s is next
polled at +60.2 s, never again at +30.1 s, the second slot of a 31.2345674 s
grid is +62.469135 s, not +62.469134 s, and the third slot of a 34.5067895 s
grid started at +0.700001 s (exactly +104.2203695 s) is +104.220370 s, and
the third slot of a `"0.600000075m"` grid started at +0.250002 s (exactly
+108.2500155 s) is +108.250016 s, never the +108.250015 s the float product
would give. The
deadline `pollStartedAt + max` is computed the same way, so a `max` of exactly
`k` cadences puts the deadline on slot `k`, where the deadline wins the tie; the
record keeps `pollCount`, `lastPollAt`, `lastExitCode`, `lastOutputTail` and
`nextPollAt`, so an engine resumed mid-deferral continues on the same schedule.
A poll is not a hat iteration and spends no iteration, budget or no-progress
step. Polls keep that grid, and the deadline is honoured, while any hat's
iteration is running: the loop polls every due slot beside the hat on its own
thread, records and arbitrates each result, and commits a release then, without
waiting for the iteration to end (an iteration ending while a poll runs waits
for that poll, which is bounded, and records it first). Each task's poll runs on
its own, so one task's poll, however long it runs inside its bound, never holds
back another task's slot or deadline: a slot that comes due starts that task's
poll beside it, every later slot of that task does too, and a deadline that
passes releases that task then, whether a hat is running, an ending iteration is
waiting for a poll, or the loop is idle. A poll belongs to the loop, not to the
wait that started it: one that is still running when that wait ends goes on and
records itself when it returns, so the loop is never held longer than one poll's
bound, and a task never has two polls running at once. What a poll writes to
`tasks.json` beside a worker is the engine's bookkeeping, not that worker's
progress, so it never resets the no-progress count. Exit 0 releases the task (`releasedBy: "condition"`); reaching `deadlineAt`
first, that is `max` or `deferredUntil`, releases it as `"timeout"`, and the
task's next worker prompt says the condition never came true. The deadline is
checked again when a poll returns, so a poll that finishes at or past
`deadlineAt` releases the task as `"timeout"` even if it exited 0. The operator's
`/tasks/{id}/undefer` releases it as `"operator"`. The route only queues the
release and records when it was accepted; the loop arbitrates it against a
racing poll or deadline on its own thread before it commits any release. A
release accepted while a poll runs wins over that poll's result, and one
accepted before `deadlineAt` wins over the timeout even when the poll returns
past it: the task is released once, as `"operator"`, with one `task.undeferred`
and no `task.deferral_condition_met` or `task.deferral_timed_out`. A release
accepted after `deadlineAt` loses to the timeout and is dropped without an
event, also when the loop drains it at the selection boundary after another
task's worker returns: that boundary leaves such a request to the consumer that owns the
winning trigger, which releases the task as `"timeout"` (or `"tasks"`). A report may carry `untilTasks`
and an object-valued `until` together, and a deferral then has several ways
out: the tasks, the condition, the bound and the operator. The first one
actually met releases it, judged by the moment each became true and never by
which consumer looks first or by the clock at the boundary where the loop
looks: the tasks count from the moment the write that made every one of them
satisfy a dependency landed on the record (the engine stamps it as
`deferredBehindSatisfiedAt`, read from the clock at the commit boundary: the
last step before the replacement that commits the authoritative record, its
temp file already written. The temp file is rewritten to carry the stamp and
the clock is read again after that rewrite; when a trigger of the deferral --
its bound or an operator request already accepted -- fell after the stamp and
at or before that reading, the stamp is read again and the temp file rewritten,
until none did, and only then is the record replaced. So the stamp orders every
trigger exactly as the replacement's own moment does: a bound reached while the
temp file carrying the stamp was still being written comes before the tasks,
and one reached only during the refresh of the agent-readable view copy (the
view refresh comes after the replacement) comes after them. The stamp is
carried by that same replacement, so the satisfied statuses and their moment
land together or not at all: no stop, failed repair-and-retry or slow or
interrupted view refresh can leave the record showing the tasks satisfied
without their moment. A retry after a replacement already landed keeps the
moment that replacement carried; a retry whose earlier attempt never replaced
the record reads the clock again. A write that ends in a `record_write` fault
has one of two outcomes. When the fault comes before any replacement landed,
the write committed neither the statuses nor their moment, so the tasks are not
met. When a replacement landed and only the repair-and-retry after it failed
(its chmod, then the retry's replacement), the record keeps both, the statuses
and the moment that replacement carried. Nothing is stamped before the write
begins, the stamp never predates the landing by a stretch in which a trigger of
the deferral fell, and a resumed engine reads the moment from the record; a
request accepted
or a bound reached while the write was still landing comes before the tasks; it
clears the stamp if one of them stops satisfying), the
bound from `deadlineAt`, the operator from the moment the route accepted the
request, and a poll's exit 0 from the moment the result was in hand (read as
soon as the poll returns, before the loop records the poll, so a request
accepted or a bound reached while the poll is being recorded comes after it).
A trigger counts once its moment is at or before the clock as the loop
arbitrates, not at an earlier reading: a poll that fails at +39 s, a bound at
+40 s and a request accepted at +41 s while the poll is recorded release the
task as `"timeout"`. Moments are compared to the microsecond, the resolution the
stamp is written at, wherever two of them meet (a bound or a poll slot against
the clock, the winner against a request's acceptance), so a request accepted at
+60.749999762 s ties a bound of +60.750000 s and the bound wins the tie. A bound
is recorded at that resolution too: the task's `deferredUntil` and a
condition's `deadlineAt`, `pollStartedAt`, `lastPollAt` and `nextPollAt` keep
the instant given, in the engine's whole-second form when it is a whole second
and to the microsecond otherwise, so a bound of +300.750 s loses to a request
accepted at +300.250 s, and a condition started at +0.625 s with a 30 s
interval and a +60.250 s bound runs no poll at +60.125 s (its next slot is
+60.625 s) and is released by the timeout. So tasks done at
+299 s release the task as `"tasks"` although the bound (+300 s) has passed by
the time the loop observes it, and a request accepted after the tasks were done
loses to them and is dropped without an event, as does one that lost to the
bound. Moments that are equal go to the bound, then the tasks, then the
operator, then the poll. Only the winning release is committed and recorded: one
write and one `task.deferral_released`, with `task.undeferred`,
`task.deferral_condition_met` or `task.deferral_timed_out` only for the winner,
and a request that lost is drained with that release, so a later deferral of the
task is not released by it. A record without the stamp (one written before the
engine stamped it) counts its tasks from the moment the loop observes them.
An early release by the condition, the
timeout or the operator removes the `dependsOn` edges the deferral added. A
deferral is not required to have a command to carry a time bound: `untilTasks` combines with a
time bound alone, given as `deferredUntil` beside it or as a time-string `until`
(not both, and no later than the job deadline). The bound is validated, recorded
as the task's `deferredUntil` and is a release condition of its own: when it
passes before the tasks are done, the loop releases the task once, as
`"timeout"` (`task.deferral_released` with `releasedBy: "timeout"`, `deadlineAt`
and `ids`), removing only the edges the deferral added; the same arbitration
(first trigger actually met, by moment) applies as with a condition. The
operator's undefer recognises a deferral that waits only on tasks, with or
without a time bound: the route accepts it (`200`, nothing written), the loop
releases it once as `"operator"` and removes only the added edges. A deferral
that still has a release of its own that does not need the tasks (a time bound
or an `until.cmd` poll) is not blocked by the edges it added: a dead task among
them does not make the plan `unreachable` or keep the poll from running, and
the task is released by that trigger or by the operator; a deferral with no
such trigger is doomed by a dead task it waits behind, as any blocked task is,
and so is a task whose own (ordinary) `dependsOn` holds a dead task. A time-only deferral
(a string `until`, recorded as `deferredUntil`) is released as on 0.40 when its
time elapses: the record is cleared, a log line names it, and no
`task.deferral_released` is emitted, so an 0.40-shaped run emits the same events.

### 4.6 Steering, pause, interrupt, abort

Steering is a file, not a message queue. Each message lands in
`steering/NNN-<name>.md` with an engine-assigned sequence prefix;
`steering/.consumed.json` lists the names already actioned, and everything else
is pending.

- Pending steering is injected into the next `planning` or `worker` prompt under
  `## Operator steering (MUST take priority)` and marked consumed once **that
  iteration has finished cleanly** (`steering.consumed` names the file and the
  iteration). Delivery is therefore at-least-once and application at-most-once:
  an iteration that fails, is interrupted, times out or dies with the engine
  leaves its notes pending, and the next actionable iteration is handed them
  again (issue #34 — marking them at iteration *start* recorded a note as
  applied that nothing ever acted on). The ordering is the guarantee: build the
  prompt → run the agent → record the outcome → append to `.consumed.json`; the
  marker write is idempotent, so no name can be recorded or evented twice.
  `iterations/NNNN/meta.json` records both halves — `steeringDelivered` (what
  was in the prompt) and `steeringConsumed` (what the outcome earned).
- `review` and `verify` are pure verification roles whose prompts carry no
  steering instructions, so they must not consume it
  (`STEERING_ACTIONABLE_PHASES`): they get a read-only note that steering is
  waiting for the next actionable phase. Marking it consumed there would record
  it as actioned and silently discard it.
- The **steering ledger** (task 034) is the run-scope, engine-owned join of
  those two halves: `state.steering_ledger` pairs every `steering/NNN-*.md`
  file with the engine's own `steering/.ledger.json` bookkeeping (consumption
  timestamp and iteration, the steer hat's `settled` claim, its settlement
  `notes` and the resulting application status — `applied`,
  `partially-applied` or `pending`, the `STEER_APPLICATION_STATUSES`
  vocabulary). `LoopSupervisor._steering_ledger_context` renders it into
  EVERY hat's prompt from `build_prompt`, the same engine-side surfacing
  `_operator_amendment_review_context` and `_petitions_review_context` use, so
  a verifier or reviewer can see what was steered, what was applied and what
  is still pending. A steering file nobody has settled yet appears as
  `pending` in the very next iteration's prompt, with no record written. The
  semantics are stated in the rendered text and in `prompts/task-verify.md`
  and `prompts/review.md`: the ledger INFORMS (never fail work for conforming
  to an applied steer; weigh a pending steer when judging staleness), but a
  steer is NOT a waiver — only operator amendments in `/config/amendments`
  waive an obligation (§13.4).
- A `VERIFIED` verdict is refused while the exit gate
  (`LoopSupervisor._terminal_success_blockers()`, the one predicate
  `_step_review` asks -- v0.24 task 015/E.1 retired the off-budget grace
  review's own second call site) names anything: an **unsettled**
  steering file, a **non-terminal steering-origin task** (task 013,
  requirement I, #98 — `settled` is not `done`), or a **non-terminal cure
  task** (v0.23 requirement D.1, #220 — engine-inserted cure/remedy work,
  including the REFUTED petition remedy a run-ending review inserts under
  requirement D.2; since PRD v0.42 A.2 the one predicate `state.is_review_cure`,
  so a task of any origin whose `supersedes` chain reaches a review-cure task of
  the current cure pass counts too). The verdict is discarded and
  the run defers ONCE back to `worker` through the declared edge that names
  the blocker being acted on — `steering_pending_at_verified` while anything
  on the steering side is outstanding, `review_cure_pending_at_verified` when
  the non-terminal cure task is all that is left, and
  `form_reverify_pending_at_verified` when a `petitioned` task with a pending
  form re-verification (PRD v0.43 A.7) is (`LoopSupervisor.
  _pending_at_verified_guard`, the one choice site);
  the dispatch loop then routes to the `steer` hat (unsettled message)
  or lets the worker's own scheduler finish the outstanding task, and review
  is asked again the ordinary way. Nothing reads pending steering after a
  terminal state, so going terminal there would strand it forever.
- Every terminal write records `unconsumedSteering`, so stranded steering is
  visible from `status.json` alone.

**`paused` is the operator's alone (v0.36 requirement A).** `ralphctl pause`,
the hub and `POST /pause` are the operator's ways to write `state: "paused"`,
and `LoopSupervisor.pause(note)` is the only code that does
(`_persist_operator_pause`): it takes no engine reason, because the engine never
pauses itself. The hold is persisted to `status.json` before the loop waits on
it -- `state: "paused"`, `pausedBy: "operator"` and, when the operator gave one
(`ralphctl pause <run> --note <text>`, `POST /pause {"note": "..."}`), the note
as `pauseNote` -- and `unpause` clears all three. Every engine stop is persisted
the same way before the engine waits on it (`awaiting_input` with its
`inputQuestion`, `exhausted` with its `exhaustedBudget`, a terminal state); there
is no reasonless in-memory hold. A pause never overwrites a question or a hold:
pausing an `awaiting_input` or `exhausted` run leaves its state alone. `unpause`
releases a `paused` run and nothing else: on an `awaiting_input` run it is
refused (`409`, exit `5`) naming `ralphctl answer <run>`, and on an `exhausted`
run naming `ralphctl resume <run> --iterations|--timeout|--approaches +N` for the
budget that ran out (`state.unpause_refusal`, one wording for the engine's
`POST /resume`, the CLI, which checks `status.json` first because an exhausted
run's engine has exited, and the hub's unpause route). The hub's run page shows
an **Unpause** button on a `paused` run, posting to `POST
/api/runs/<id>/unpause`.

**The engine's own stops are not pauses (v0.36 requirement F, C.5).** The judge faults, the rate-limit
ceiling and a provider refusal either recover or end the run: a judge no-verdict,
an unreadable review verdict or an unusable findings channel that outlives the
`judge_retry_max` retries is an infra fault under the outage budget (`LoopSupervisor._judge_fault_backoff`: the same
budget `infra_outage_budget_s` and backoff schedule as every other infra
fault, a usable verdict ends the episode) that ends `failed` with verdict
`unreviewed` once spent; the rate-limit ceiling and a refusal each end `failed` with an `ending`
of their own (§5.2's identifier table names both), each
resumable through `ralphctl resume` at the point `_resume_point` computes (the
ceiling with `--rate-limit-wait +N`). There are four non-findings parks (the fourth, the dead-end park, is described
below with the dead end). One is a
secret found in a commit: `LoopSupervisor._park_for_commit_secret` faults the
assigned task and writes `state: awaiting_input`, `pauseReason: commit_secret`
and `inputQuestion` with `kind: secret`, `trigger: commit_secret`, `judge:
null`, the hit's `sha`, `part` and `variable` (never the value), the offending
range (`baseSha` / `headSha`), `expiresAt: null` (it never expires, whatever
`input_timeout_min` says) and `onTimeout: never`. A ruling does not release it.
Its one answer is `ralphctl answer <run> --secret-handled` (`POST /answer
{"secretHandled": true}`): the engine re-runs the commit scan over `baseSha`
up to the workspace's CURRENT HEAD with the live redaction map and refuses
(`409`, naming the commit, part and variable) while it still hits; once the
range scans clean it clears `commitSecretScanHit`, emits `input.answered` and
the run continues at the worker. A `note` (`--note-file`, with `name`) on that
answer is recorded as a ruling under `rulings/` once the scan is clean, and the
response and `input.answered` carry its file name as `rulingFile` (v0.42 B.5); a
note that is not a non-empty string refuses the answer with the park held.
The second is the petition hold (v0.38 A.5):
`LoopSupervisor._park_for_petition_hold` writes `pauseReason: petition_hold`
and `inputQuestion` with `kind: petition_hold`, `trigger: petition_hold`,
`expiresAt: null` and `onTimeout: never` when the prompt adjudication episode
left a held petitioned task unsettled, or found no open petition to adjudicate;
the hold covers every actionable task that waits on an unsettled `petitioned`
task directly or through a chain of dependents (`state.task_blocked_by_chain`),
a pending task of a phase behind the open phase's closed gate included.
`ralphctl answer <run>` releases it once an `amend` waiver or status ruling is
recorded; an applied `amend --reopen` of a task `inputQuestion.heldTasks` names releases
it with no answer, and `ralphctl abort <run>` ends the run `aborted`.

The third is the unchanged-review park (v0.38 B.1/B.2). Every final-review
dispatch, and every retry attempt inside one (an attempt the engine cut short, a
truncated or empty reply re-asked), records, in the approach's state (`status.json` `reviewStateKeys`, per
approach: `dispatched` and `verifiedDeferred`), a **review state key**: the
workspace HEAD sha plus the sorted `(task id, status, settled)` triples over every
task of the plan (`settled` is true only for a `petitioned` task the settled rule
covers). A VERIFIED verdict that defers to the worker ("VERIFIED verdict
deferring") stores the key the attempt that returned it was dispatched on (its
`dispatched` key, never the first attempt's and never one re-read when the verdict
arrives, so a HEAD that moved while the review ran, or that only an unanswered
earlier attempt saw, is judged by the next dispatch), with the verdict and the blockers that held it, under
`verifiedDeferred`; a later dispatch supersedes it. `_step_review` compares the key
alone before it dispatches, whichever edge entered it: each of the
`worker -> review` edges of `transitions.TABLE["worker"]` that the loop takes
(`verdict_ready`, `blocked_with_failures`, `petition_held_no_task_bound` and
`unsatisfiable_and_nothing_left`; the declared `doomed_plan_unverifiable` edge is
no longer taken, an unreachable plan being a dead end above), and a resume; the stored blockers are context
for the park question, never part of the comparison, so a steering message the
`steer` hat consumed without moving HEAD or a task is no change. On the
petition-held route the worker spends no no-task iteration when the key equals the
stored one: it goes straight to `review` (guard `petition_held_no_task_bound`),
unless the plan also holds a blocked task (a task on another branch waiting
behind a `failed` or `skipped` one), which makes it an `unreachable` dead end
(below) that is never reviewed and never reaches the key comparison. An
equal key does not dispatch, and there is no exception for a blocker that went away
outside the key (a steering message since consumed, a blocker that is gone from the
recorded list): the key alone decides, and the remembered VERIFIED is never taken
in place of a dispatch.
`LoopSupervisor._park_for_verified_unchanged` writes
`pauseReason: verified_unchanged` and `inputQuestion` with `kind:
verified_unchanged`, `trigger: verified_unchanged`, `judge: review`, `expiresAt:
null` and `onTimeout: never`, and takes `review -> paused` (guard
`verified_unchanged`). `inputQuestion.heldTasks` names each non-terminal task
(`taskId`, `title`, `status`, `blockedBy`) and `inputQuestion.text` says what
blocks each. `blockedBy` is the task's own `dependsOn` entries that are not
satisfied: an unfinished live prerequisite (`pending`, `in-progress`,
`validation-failed`, `awaiting-validation`), a `failed`/`skipped` one, an
unsettled `petitioned` one, or an id the plan does not hold; a satisfied
dependency (`completed`, `validated`, `superseded`, a settled petitioned task)
is never listed, and the text prints exactly the same ids (`blocked by nothing`
when the list is empty). A changed HEAD, or a changed status of any task (including one an
operator ruling applies at the top of `review`), dispatches the review normally,
unless the plan then holds a blocked task (a ruling `skipped` on a task others
wait on, say): that plan is the `unreachable` dead end (below) and is never
reviewed.
`ralphctl answer <run>` with no option releases the park (`input.answered`,
`outcome: "verified_unchanged_released"`); the run re-enters `review`, which
first checks for a blocked task (a plan that holds one is the `unreachable` dead
end, never reviewed) and then compares the key again, so a release with nothing
changed parks again without a review dispatch. Both releases share one answer contract (`POST /answer`, docs/api.md): a non-empty `waive` or `accept`, any `cureRounds` or `approaches` value (`0` included) or `secretHandled: true` is refused (`409`, nothing written, still parked); unknown keys, `secretHandled: false`, a `null` or `[]` value and a `name` sent without a `note` are ignored, while a non-empty `note` is recorded as a ruling under `rulings/` once the answer is accepted (v0.42 B.5; the response and `input.answered` carry `rulingFile`) and a note that is not a non-empty string refuses the answer with the park held (`409`, nothing written) -- the same holds on a `dead_end` and a `secret` park; the `200` response is exactly the `input.answered` payload (`outcome`, `kind`, `approach`, plus `heldTaskIds` on the petition hold), with no `judge`, waiver or `inputAnswer`, and with `rulingFile` exactly when the answer carried a `note`. A bare `ralphctl unpause` is refused.

**Dead ends (v0.41 A).** The engine, never a hat, detects exactly four kinds of
dead end. A *dead task* is `failed` or `skipped` and never satisfies a
`dependsOn` edge; a *blocked task* is a non-terminal task with a dead task
anywhere in its transitive `dependsOn` (a task waiting on its verifier
included; a `petitioned` dependency is a hold, not a dead task). `unreachable`:
the worker loop is about to leave for review (nothing selectable, nothing in
progress) while a task is blocked; it is checked when nothing is selectable and
every open task is blocked, when a dependency-graph fault coexists with a
blocked task, and again at every exit of the worker loop towards review. The
plan can still change after that last check (an operator status ruling applied
at the top of `review`, or at a restart, while the run was parked), so it is
checked once more each time the run enters `review` or the final peer verdict
gate, by any edge (a released park included), after the rulings are applied
and before the review state key is compared: a plan that holds a blocked task
there is the `unreachable` dead end and is never reviewed: the judge is not
dispatched, no `verified_unchanged` park is taken, and the run goes back to the worker loop
(guard `unreachable_not_reviewed`, from `review` or `verdict_gate`).
`no_selectable`: nothing is selectable, nothing is blocked and non-terminal
tasks remain (the `dependsOn` cycle or the edge to an id the plan does not
hold). `stagnation`: the no-progress guard fires. `validation_exhausted`: a task's validation attempts ran out and it became
`failed`, detected at that moment (right after the verify that used up the last
attempt, and again when the worker loop ends, before its budget check), before
the scheduler picks the next task, whether or not anything depends on it, once
per task and approach. `stagnation` and `validation_exhausted` are both
detected before the worker loop's budget check, so one reached on the budget's
last iteration is still recorded, and a dead-end park reached there is taken and
holds in `awaiting_input` like any other: it is left by `ralphctl answer <run>`,
by an applied `amend --reopen` of a task the park names, or by `ralphctl abort
<run>`, which ends the run `aborted` with no answer. Each detection emits
`dead_end.detected` (`kind`, `taskIds`, `approach`) and sets `status.json`
`deadEnd` (`kind`, `tasks`, `approach`, `state`: `resolving` while the resolver
works, `escalated` once the dead end is with the operator or follows its
fallback); `deadEnd` is absent when there is none (it is cleared when the worker
loop starts, when a park is answered and when a validation-exhausted task has
been handled). **An unreachable plan is never reviewed**: with either setting it
leaves the worker loop for dead-end handling, never for `review`, and spends no
cure pass. `job.yaml` `dead_end` (`resolve`, the default, or `pause`; `ralphctl
start --dead-end`, recorded with `dead_end_source`: `default`, `template`,
`flag` or `resume`; changeable by `ralphctl resume --dead-end`; shown by
`ralphctl status`) picks who handles it. With `resolve` the dead end goes to the
resolver (`LoopSupervisor._dispatch_dead_end_resolver`, below); a resolver
`escalate` reply parks the run on the dead-end park below whatever the kind
(`deadEndKind` names it, `stagnation` and `no_selectable` included); when nothing
resolves it, `unreachable` parks, `validation_exhausted` carries on as on 0.40,
and `no_selectable` and `stagnation` follow their 0.40 fallbacks (the uncharged
graph-fault replan; archive and replan). With `pause`, `unreachable` and
`validation_exhausted` park in `awaiting_input`: `pauseReason`:
review's findings-park key (the identifier table of §5.2's compatibility text), `inputQuestion` with `kind: dead_end`, `trigger:
dead_end`, `deadEndKind`, `tasks`, a `text` naming the kind and the tasks,
`expiresAt: null` and `onTimeout: never`. `no_selectable` and `stagnation`
behave exactly as on 0.40 under `pause`. `ralphctl answer <run>` with no option
releases the park (`input.answered`, `outcome: "dead_end_released"`) after the
operator repaired the plan; the worker loop re-reads it from the top, and a plan
that is still stuck parks again. An applied `ralphctl amend <run> <task> --reopen
--file <ruling>` releases the park itself, with the same `input.answered` event
and no answer, only when the reopened task is one `inputQuestion.tasks` names; a
reopen of any other task is applied but leaves the run parked, so an answer still
follows it. `ralphctl abort <run>` ends the run `aborted` without an answer.

**The resolver hat (v0.41 B).** `resolver` is the eleventh `MODEL_HATS` entry.
It resolves through the lineup like any hat (`model_overrides`/`models`,
`model_tiers`, `harnesses`, `thinking_overrides`), and a lineup with no `resolver`
entry runs it where the `review` hat runs, model, harness and thinking, never the
worker's: with no `model_tiers.resolver` and no `model_overrides.resolver`, it borrows
`model_tiers.review`, so at every tier it runs on the model review runs on at that
tier, in dispatch, the provisioning table and the spend-cap lineup alike (`start`
writes the `review` hat's harness into `harnesses:` for it unless the registry, the
template or `--harness-for` names `resolver`). It is a row of the provisioning table,
a valid hat cap key (`--spend-cap resolver=N`, `spend_caps`), and its iterations are
priced, counted under its own hat and `total`, infra-retried and refunded like any
other hat's. Its prompt is `prompts/resolver.md` (builtin, mount-overridable, not in
`PROMPT_NAMES`): it explains the four dead-end kinds and the action that fits each
(a superseding `plan_edit` for `validation_exhausted` and `unreachable`, a `plan_edit`
that repairs `dependsOn` for `no_selectable`, a `plan_edit` or an `escalate` for
`stagnation`, a `petition` for an obligation that is impossible as written), and it
states in full the four limits of a plan edit: the resolver may not change an existing
task's `successCriteria`, may not set a task `validated`, `completed`, `done` or `in-progress` (nor any status
but through `skip`), may
`skip` only a task that a task inserted in the same edit names in `supersedes`, and must
re-point every dependent of a skipped task in the same edit (the one exception, v0.43 A.6: an edit that inserts exactly one task that `supersedes` exactly one `failed` or `petitioned` task is normalised so that the engine re-points those dependents itself, below); an edit that breaks one is
refused as a whole and is a contract break. The engine appends a `## Dead end` block to
the prompt, built by `engine/resolver.py` from the task table, the event log, the open
petitions and the budgets alone (never from git, so it assembles identically in a
workspace with no repository): the kind and the approach; for each task involved its
`successCriteria`, `dependsOn`, dependents, `failureKind`, `validationAttempts`,
`tierLadderExhausted`, status history (the `task` events) and every verify rejection
`reason` in order (the `task.verify_rejected` events, below; a run dir recorded before
that event existed shows the task's latest `validationNotes`); for a task the operator
has ruled on, the latest replacement ruling covering it (v0.42 B.6: the newest
`state.amendment_entries` entry for that `taskId`, mode `replace` or an applied
`reopen`, stamped with this approach or with none, recorded after the task's latest
move to `failed` in this approach (a `failed` move stamped with another approach, one
that predates the latest planning pass (`phase: planning`, the same approach's uncharged
graph-fault replan included, whose plan logs a reused id as `failed -> pending`), or one
that predates the latest event that created the id anew, is another task instance's
failure and confers no authority; a steer pass that deletes a task and inserts another
under its id is such a creation however short the pass, because the insert records it
as a `task` event with no `oldStatus` marked `newInstance` (the plan diff alone would
log only an ordinary `failed -> pending`), and a marked creation is a new instance even
when it names the status the log last recorded for the id; an unmarked creation naming
that status is a resumed process's re-log, not a new instance, and a resumed
process diffs the plan against the log's last recorded statuses, so it logs no such
re-log); an entry from another approach or from before the failure is not
carried. "After" is decided by the sub-second `tsEpoch` both the amendment header and
the `task` event carry, when each agrees with its own `ts`; without both, the ruling
must fall in a later second than the failure, so one whose order inside a single
second cannot be shown is not carried), with the prompt telling the resolver a recorded ruling is authority, not
a question, so a task with no covering ruling reads exactly as before; the open
petitions; the plan's numbering (the highest numeric task id, and the id the first inserted task takes,
the highest plus one, zero-padded like the plan's ids); and the budgets left
(`dead_end_resolutions` per run, default 6, and `dead_end_resolutions_per_task` per
task, default 2, less what `status.json` `deadEndResolutions` records). The resolver's
contract is its own (`transitions.RESOLVER_SCHEMA`, checked through the one schema
validator and `transitions.resolver_report_errors`, so a break goes through the existing
contract ladder): the reply carries exactly one of `plan_edit` (`operations`, a
non-empty list of `task-insert`, `task-update` and `skip`, with an optional `reason`),
`petition` (`obligation`, `type`, `evidence`, the worker petition's own fields) or
`escalate` (`question`); any other shape, a second action, an unknown operation
(`task-delete` included) or a blank field is a contract break. A blank field is any
empty or whitespace-only string anywhere under the action, required or optional: an
optional field (`plan_edit.reason`, a `task-update`'s `justification`, a `changes`
value, a `dependsOn` entry) may be omitted, never supplied blank.

**What the engine does with the resolver's action (v0.41 B.3-B.7).** The engine
dispatches the resolver at a dead end (`run_iteration("resolver", ...)`: infra-retried,
counted and capped like any hat) unless a budget is spent, runs its reply through the
existing contract ladder (`contract.violation` per refused attempt, `contract.agent_fault`
when the ladder is exhausted), and then applies the one action. *Budgets* (Decision 9):
`dead_end_resolutions` per run (default 6) and `dead_end_resolutions_per_task` per task
(default 2) are charged one per dispatch, to the run and to every task the dead end names,
in `status.json` `deadEndResolutions` (`{run, tasks: {id: n}}`, absent until the first
dispatch, read back on a resume and shown by `ralphctl status --json`); a dead end for
which the run's budget, or the budget of any task it names, is spent escalates without
dispatching the hat. *`plan_edit`* is linted against Decision 7 by `resolver.
apply_plan_edit`, on a copy of the task table, and applied through the steer
application path (`resolver.apply_through_steer`): the steer hat's own tool broker, with
`source: resolver`, serves one `task-insert` per insert (inserts first, each after the
inserts it depends on), one `task-update` per update and one `task-update` with `status:
skipped` and the skip's justification per skip, against a staged copy of the plan; the
engine then writes the result in ONE `tasks.json` write and replays the audit the tools
produced, so the edit is logged exactly like a steer with `origin: resolver`: one
`steer.tool_call` event per operation (`source` and `origin` `resolver`, `op` naming the
resolver's operation), the status applier's own `amendment_status_applied` per skip
(`previous` is the status the task held, `source` `steer`, `origin` `resolver`) and the
usual `task` events. A steer tool that refuses an operation, or a staged plan whose ids,
statuses or edges differ from the plan the lint approved, writes nothing and is a contract
break. Row order is not part of that comparison: an insert may depend on an insert the edit
lists after it, and the written plan keeps the inserts in the order the edit listed them. An inserted task lands `pending` with `origin: resolver`, its `supersedes` list, the
superseded task's `tier`, `estimatedIterations` and phase, and a criteria baseline. The edit is refused as a
whole, `tasks.json` untouched and the contract ladder asking again with the reason, when it
changes an existing task's `successCriteria`; writes a status through `task-update`
(`validated`, `completed`, `done` and `in-progress` by name; `skip` is the only status
move a resolver has); skips a task no task inserted in the same edit names in `supersedes`
(or one whose status cannot move to `skipped`); leaves a dependent of a skipped task
naming it, or naming no task that supersedes it (a dependent the same edit also skips
included); uses an operation outside `task-insert`,
`task-update` and `skip` (`task-delete` included); inserts ids that do not continue the
plan's numbering (Decision 8: the highest numeric id plus one, then the ids after it,
zero-padded like the plan's ids and compared as numbers, so `999` and `1000` follow `998`); or breaks a dependency it touches (an id the plan does
not hold, a self-edge, a cycle). The same lint runs again against the plan as it stands
when the edit is applied. *The ruling check (v0.42 B.6)*: for each task of the dead end a covering replacement ruling applies to (above), an inserted task that names it in `supersedes` is its successor, and every such successor must carry the ruling's text in full in its own `successCriteria` (compared with whitespace collapsed; `resolver.amendment_backing`): one carrier does not excuse a sibling successor that drops it. A dependent the edit re-points off the covered task (its new `dependsOn` no longer names it) must name at least one carrying successor, so the replacement the dependent actually waits on holds the ruled criteria. An edit that breaks either rule is refused through the contract ladder naming the ruling file, at the lint and again when the edit is applied (a refusal then is a `contract` escalation); it is not amendment-backed. A covered task the edit neither inserts a successor for nor re-points a dependent off is neither refused nor backed. *The replacement re-point (v0.43 A.6)*: a resolver `plan_edit` that inserts exactly one task that `supersedes` exactly one task that is `failed` or `petitioned` is normalised once, as a whole (`LoopSupervisor._repoint_resolver_replacement`, from `_normalize_resolver_edit`, before the ruling check and the lint, so the check, the lint and the application all see the same edit; the steer broker the edit is applied through does not normalise it a second time): one `task-update` per task whose `dependsOn` names the superseded task swaps it for the inserted task. A dependent the edit already re-points (its explicit `dependsOn` update no longer names the superseded task) is left as written, and the lint refuses the whole edit when that update names no task that supersedes it ("no longer names a task that supersedes it", as for a skipped task's dependent), since the dependent would run before any replacement validates; an explicit `dependsOn` update that still names it (one that only adds an unrelated edge, say) has the superseded task swapped for the inserted one inside that update. The whole edit is refused with the lint's usual error naming the task when the re-point would change a task that is `in-progress` or `validation-failed`, create a `dependsOn` cycle (the inserted task's own `dependsOn` naming the task it supersedes included: re-pointed, it would depend on itself), or add a dependency on a later phase (a `dependsOn` update that adds an edge onto a later phase is refused by the lint for every update; the edge is checked once every operation of the batch has applied, against the dependent's and the target's final `phase`, so a `phase` change in the same update or a separate one, before or after it, counts for the engine's implicit re-point and the resolver's explicit one alike, and the error names the dependent, the replacement and the later phase). An edit inserting several tasks that supersede the same task is not re-pointed: the lint names each dependent it still leaves on that task and refuses the edit (with the donor skipped, "still depends on skipped task"; with a `failed` or `petitioned` donor left unskipped, one error naming every such dependent and the successors), and its explicit re-points apply as written. `task.dependents_repointed` is emitted once the edit is accepted. A single steer `task-insert` of the same shape (`hat_tools.SteerToolBroker.repoint_replacement`, set for the steer hat only) re-points in the same call and is refused, inserting nothing, for the same three reasons. The successor is validated like any task and a dependent becomes selectable when it is `completed` or `validated`. *The cure carry (v0.43 A.4)*: before that check and before the lint, the engine normalises the edit (`LoopSupervisor._normalize_resolver_edit`, in place, idempotent): an inserted task that `supersedes` a review cure (`state.is_review_cure`) has that cure's effective `cured_when` appended to its `successCriteria` (`state.carry_cure_criteria`) unless the text is already in it verbatim (an insert naming no `successCriteria` at all gets the clause as its whole criteria) -- the `cured_when` of the nearest review-cure task its `supersedes` chain reaches (`state.cure_replacement_chain_ids`: a cure that reopened an earlier pass's finding carries its own `cured_when`, so a substitute for it carries that, never the historical root's), or, when an operator `amend` ruling replaced the criteria of a task on that replacement chain (the nearest one, two hops included), the ruling's text, or nothing when it waived them -- so the lint, the ruling check and the application all see the same edit. `cure.criteria_carried` is emitted per appended clause once the edit is accepted; a single steer `task-insert` (`hat_tools.SteerToolBroker`'s `carry_cure_criteria` hook) is normalised the same way and emits it once the tool inserted the task. The resolver's reply schema is unchanged: the check is the engine's, and decides no task's status (the successor is validated like any task, and its dependents, re-pointed by the same edit, become selectable when it is `completed` or `validated`). *`petition`* is filed with `petitions.file_worker_petition`
(the engine's own writer; an obligation already filed is refused by the ladder) and the
mid-run adjudication episode is dispatched exactly as for a worker's petition (the review
hat rules, `_review_verdict` applies the ruling: CONFIRMED is recorded at run scope and
exempts the obligation, REFUTED is recorded and exempts nothing); the dead end reports
`edited` only when the ruling changed the plan, otherwise it follows its fallback.
*`escalate`* parks the run in `awaiting_input` (the dead-end park above: `inputQuestion.
kind: dead_end`, `text` leading with the resolver's question and followed by the dead-end
question's own text); `ralphctl answer` (the dead-end release above) resumes the worker
loop. *Events*: `dead_end.resolved` (`kind`, `action`, `taskIds`, `approach`; for
`plan_edit` `inserted`, `updated`, `skipped`, the optional `reason` and, only when a ruling backed a successor, `amendments` (one `{taskId, file, mode, ts, successor, successors}` per covered task: the ruling's identity, the first successor that carries it and every one); for `petition`
`petition`, the obligation that identifies it, and `petitionType`) and
`dead_end.escalated` (`kind`, `taskIds`, `approach`, `reason`: `resolver` when the
resolver escalated, with its `question`; `budget` when a budget was spent; `contract` when
the ladder was exhausted or the edit stopped being valid before it was written). The
notifier receives every `dead_end.escalated` (for `resolver` as the park's own message).
A `budget` or `contract` escalation does not park by itself: the kind follows its
fallback, which parks an `unreachable` plan.

**Where each trigger reaches the resolver (v0.41 C).** Under `dead_end: resolve` every
detected dead end is handed to the resolver (`_dispatch_dead_end_resolver`) before the
fallback its kind had on 0.40, at the point that kind is detected. *`validation_exhausted`*:
right after the verify that used up a task's last attempt, and again at the top of the
next worker pass, before the scheduler selects a task, so the iteration after the third
rejection is the resolver, never a worker on another task. A rejection that exhausts a
task ends the verify batch it occurs in: tasks of that batch still awaiting validation
keep their status and are verified after the resolver, never before it.
*`no_selectable`*: at the graph fault, before the uncharged replan; a `plan_edit` after
which the scheduler has a task to select resumes the worker loop on the same approach (no
`graph_fault` event, no `graphFaultApproaches` entry), and every other outcome falls
through to the 0.40 replan at once: a spent budget, an exhausted contract ladder, an edit
that leaves the graph stuck, and an edit that removes the original fault yet leaves
nothing selectable (a cycle broken by pointing an edge at a dead task) included. The
edit stays applied; the replan's planning prompt sees the plan it left. *The no-progress guard*: when it fires, before the archive and
replan, once per episode of the guard. An episode is an approach plus a counter this
process holds (`_stagnation_episode`): it ends when the resolver's `plan_edit` (or
petition ruling that moved the plan), or the operator answering the resolver's
escalation, resumes the worker loop on the same approach, so the guard firing again
afterwards is a new episode and may dispatch the resolver again, while the guard firing a
second time inside the episode that already had its dispatch archives and replans without
one. A spent per-run or per-task budget escalates (`dead_end.escalated`, reason `budget`)
and the approach is archived and replanned as on 0.40. The guard's threshold (three
iterations without progress) and the validation attempt limit are unchanged. Nothing a
trigger hands the resolver reads git, so a workspace with no repository detects and
resolves each kind with the same events and the same `tasks.json`.

**The final peer verdict gate shares the key (v0.38 B.3).** When the gate
(`JobConfig.peer_verdict_gate`) returns a usable verdict (approved or rejected),
`_step_verdict_gate` stores the key it was entered on under `gateJudged` in the same
approach entry of `reviewStateKeys` (a dispatch that yielded no usable verdict
stores nothing: it judged nothing). A
later entry into the gate on an equal key, for instance a release of the gate's own
operator-input park with nothing changed, does not dispatch the gate hat: it parks
`awaiting_input` with the same `verified_unchanged` question (`judge:
verdict_gate`, no `heldTasks` unless a task is not terminal), taking `verdict_gate
-> paused` (guard `verified_unchanged`). `ralphctl answer <run>` with no option
releases it and the run re-enters `verdict_gate` (guard
`paused_resumed_verdict_gate`), never `review`, which compares the key again. A
changed HEAD or task status dispatches the gate normally, unless the plan then
holds a blocked task: the gate is entered with the same `unreachable` check as
`review` (Dead ends, §4.6), and such a plan is never reviewed or judged. The key alone decides, as it
does for the final review: `gateJudged` records the key and nothing else, so a
budget change since that verdict (an operator cure-round top-up through `ralphctl
budget <run> --cure-passes`, or a lowered allowance) never re-opens a key the gate
already judged. The key is compared before the budget: the park dispatches and
charges nothing, so an iteration budget lowered to (or below) the iterations
already used (`ralphctl budget <run> --iterations`, `PATCH /config/budget`) or a
passed job deadline parks `verified_unchanged` on an equal key rather than taking
the `exhausted` hold; only a changed key meets the budget check, and an operator
abort still ends the run through its own tail. The park also holds with no
budget left: `_step_paused` takes the out-of-budget tail over every other park
(review's own `verified_unchanged` park included) but not over the gate's, so
each release with nothing changed re-enters `verdict_gate` and parks again. A
cure round on a rejection the gate already returned is spent by answering the
gate's own operator-input park (`ralphctl answer <run>`, optionally after
`ralphctl budget <run> --cure-passes`), which takes the cure-pass edge from the
recorded rejection with no second gate dispatch; a top-up followed by a plain
release of that park re-enters the gate and parks `verified_unchanged`. Another attempt on the same HEAD and task triples parks
`verified_unchanged` without another gate dispatch, whether the earlier verdict
approved or rejected, and a final-review attempt on that key leaves the gate's
record in place (it only supersedes the review's own remembered deferral).

**The key applies to the final review and the final peer gate only.** A phase
review and a phase's peer gate (v0.37) never read or write it: they keep their own
rounds rule and are dispatched exactly as before.

**The operator RULING channel is a distinct one (task 013, v0.23
requirement A.2, #224), never an extension of steering or of `amend`
(§13.4).** `ralphctl rule <run> --file ruling.md --name <slug>`, `POST
/rule` and the hub run page's textarea all land through the ONE path
(`RunDir.add_ruling` → `state.write_ruling`) into `rulings/NNN-<name>.md`
under the RUN root -- deliberately not `config_root`/`amendments/`
(§13.4): `POST /rule` is handled in-container, so the write has to be
reachable from there, unlike an amendment's host-only, `:ro`-mounted
write. `ralphctl rule` refuses a bare positional message and names
`--file` rather than silently dropping the text (#224's own named
incident -- a positional message slot has previously swallowed a ruling
this way while `--file` was ignored). Each ruling is keyed to the
signature `LoopSupervisor._review_rejection_signature` computed for the
rejection it answers (persisted as `status.json`'s `rejectionSignatures`,
§5.2) -- resolved from the run's OWN current `approach` at write time,
never from caller input -- rather than to a task id, so a replan that
restarts every task id at 001 (as an amendment's task-id key does) leaves
the ruling record fully intact: `state.ruling_entries` reads every
recorded ruling for the run unconditionally, with no
approach/plan-membership scoping to compute. `LoopSupervisor.
_operator_ruling_review_context` renders all of them as an authoritative
clause of the contract, and reaches BOTH a subsequently-built `review`
prompt (via `_review_extra_context`) and a subsequently-built `verify`
prompt -- verify needs it explicitly, since it reads `tasks.json` and
honours no amendment today, so a ruling that only reached review would
come back as a verify failure. No hub-level auth and no new secret: `POST
/rule` is a POST, and the control-token gate is method-based middleware
(§13.4), so it is authenticated the moment it exists, and the hub's proxy
already forwards `X-Ralphd-Control-Token` for every mutating method.

**Every live-run pause and escalation text names the live-run levers
(task 003; v0.36: a findings park names `ralphctl answer`).** Each `_*_escalation_text` builder in `engine/loop.py`, the
notification digest (`_operator_escalation_digest_text`), the petition-hold
notice (`_petition_held_escalation_text`) and the `pause()` log message name
`ralphctl unpause <run>` to proceed -- the CLI command that POSTs `/resume`
to the LIVE engine and clears `pauseReason` -- and, wherever the pause waits
on an operator ruling (the petition-held notice and the `pause()`
message), `ralphctl rule <run> --file <ruling.md> --name <slug>` to answer;
the petition-held notice, sent once before the adjudication episode (v0.38
A.4), also names `ralphctl amend <run> --waive <task>`, `amend <run> <task> --status validated|skipped` or
`amend <run> <task> --reopen --file <ruling>`, then a bare `ralphctl answer <run>`, the exit from the
`petition_hold` park an unsettled episode raises.
The two ladder parks (`awaiting_input`) name `ralphctl answer <run>` instead
and no `unpause`: a ruling there is recorded but answers nothing. None of
them names `ralphctl resume`, which starts a fresh container over an
existing run dir and is the wrong tool for a run that is still alive. A
broken review channel no longer pauses (it is an outage-budget retry ending
`failed`/`unreviewed`, §4.2), so it has no escalation text; the commit-secret
park names only `ralphctl answer <run> --secret-handled`. (A no-progress approach and dependency-graph faults no longer
pause on their own; they heal themselves, §4.2, unless the resolver's `escalate`
reply takes the dead-end park, §4.6, whose question names `ralphctl answer <run>`.) `tests/component/engine/test_escalation_commands.py` covers every one.
The full `operator_escalation.escalation` text follows the same rule (cure
task cure-01-01-9): for the two findings parks
(review's and the peer gate's, §5.2's identifier table names their keys) it gives the
`ralphctl answer <run> [--waive <fid>...] ...` command and says a ruling is
recorded but does not answer the park.

**Every notification this engine posts is bounded by construction (task 001,
PRD requirement A, #269; widened to two more reasons by cure task
cure-01-02, PRD requirement A.1/A.2/A.6, #269).** `MAX_NOTIFY_CHARS`
(`engine/config.py`, an int below the notifier's own 16,000-character cap)
is the one ceiling every `self.notifier(...)` call site in `engine/loop.py`
passes through -- `LoopSupervisor._notify()`, which truncates with a
trailing marker on the rare call whose text still overruns despite that.
The two findings parks (review's and the peer gate's) are the two
escalation reasons whose body scales with an unbounded finding count ×
evidence length -- the #269 incident itself: a real escalation body
reached 45,876 characters and was refused `422` by the notifier's own cap,
silently, and the operator never saw it. Every ladder park (an incurable
finding, a reviewer escalation, spent cure rounds) carries a full `evidence`
clause per blocking finding, so `LoopSupervisor._operator_escalation_digest_
text` builds the SAME DIGEST for both reasons instead of posting the
full text: run id, `pauseReason`, `approach n of m`, blocking and residual
counts, the A.7 preview numbers (tasks reopened, tasks inserted, spend
this approach -- read off the same effective preview the
`operator_escalation` event's own A.7 fields carry, so the two always agree,
and all-zero when no cure pass will run over the rejection), one
line per blocking finding naming only its digest-local id and `clause`
(never its evidence), the hub URL (only when `hub_base_url` is
configured), and the exact command that answers the pause. For the two
findings parks (`awaiting_input`) that command is `ralphctl answer <run>
[--waive <fid>...] [--accept <fid>...] [--cure-rounds K] [--note-file
<path>]` (§10.4) alone: a ruling (`ralphctl rule`) is recorded but releases
nothing, and a bare `ralphctl unpause` of an `awaiting_input` run is refused
(v0.36 D). When even the per-finding lines would overflow
the cap, the digest drops to a bare count -- "*k* more findings in the
hub" -- but never drops the counts themselves. The full, un-digested text
-- every blocking finding's full `clause`, `evidence` and, whenever the
finding carries one, its own `cured_when` verbatim (a `cured_when:` line,
for both reasons; a finding without one simply has no such line) -- is unaffected and still lands on the `operator_escalation`
event's own `escalation` field (§5.4); only the POSTED notification is
capped and digested, and it carries neither a finding's `evidence` nor
its `cured_when`.

**Cure task cure-01-05-2 (PRD requirement A.1/D.1, DoD 1; widens cure-01-02's
own digest contract): every OTHER real operator-escalation pause posts a
bounded digest too, never the raw diagnostic text.** `LoopSupervisor.
_pause_escalation_digest_text` gives the commit-secret `secret` park the same header shape
`_operator_escalation_digest_text` gives the two finding-bearing reasons --
run id, `pauseReason`, `approach n of m`, spend this approach, the hub URL
(only when `hub_base_url` is configured) and the exact command(s) that
answer the pause -- but honestly, since none of these ever carries a
review findings channel or a cure-pass preview at all: `blocking`/
`residual`/`tasks reopened`/`tasks inserted` read the literal string
`unavailable`, never an invented `0` a reader could mistake for "checked
and empty." Each reason's own short, already-actionable fault summary
follows the header -- a bounded per-error
preview (never the raw validation-error text unbounded) for the two
review-contract faults -- bounded the same way the four-reason digest
bounds its own per-finding lines: once the remaining fault lines would
overflow `MAX_NOTIFY_CHARS`, the digest drops to a trailing count instead
("*k* more in the hub/events.jsonl"). Since v0.36 the two review-contract faults no longer post a digest at all (they are infra faults, §4.2); the digest builder keeps their text for 0.35 run directories. The full diagnostic text -- every `contractErrors` entry -- is
unaffected and still lands on the `operator_escalation` event itself
(§5.4); only the POSTED notification is capped and digested.

**The commit-secret park uses the same digest (PRD requirement A.1/D.1, DoD 1;
v0.36 C.5).** `LoopSupervisor._park_for_commit_secret` (task 030, PRD
requirement I.3, #210) posts the SAME `_pause_escalation_digest_text` shape
the non-finding reasons above get: run id, `pauseReason: commit_secret`,
`approach n of m`, spend this approach, the hub URL (only when
`hub_base_url` is configured), and `blocking`/`residual`/`tasks reopened`/
`tasks inserted` reading the literal `unavailable` (this park carries no
review findings channel or cure-pass preview). The fault summary is the hit's
own `sha`/`part`/`variable`, read back off the `commit_secret_scan` event just
emitted -- never the matched value. A ruling never releases THIS park (v0.36
D.1): its answer line names only `ralphctl answer <run> --secret-handled` and
states that a ruling does not release it. It emits no `operator_escalation`
event (its record is the `commit_secret_scan` event), so the
resume-into-`review` routing (`_paused_awaiting_operator_input_needed_ruling`)
never applies to it and a restarted engine re-enters `worker` (`_step_paused`,
guard `paused_resumed_secret_handled`).

**A failed escalation delivery is retried with bounded backoff, and an
exhausted retry is recorded distinctly (task 004, PRD requirement A.4,
#269).** Every escalation site in `engine/loop.py` -- the sites that park
the run in `awaiting_input` (the two findings parks, review's and the peer
gate's, through `LoopSupervisor._park_for_input`, and the commit-secret
`secret` park, `commit_secret`, through `LoopSupervisor._park_for_commit_secret`) -- calls
`LoopSupervisor._notify_escalation_delivery(text, reason)` instead of
`_notify()` directly. It reads back each attempt's own result through the
SAME `self._notify`/`self.notifier` seam (never a second HTTP client, and
never a second `notification.sent`/`notification.failed` split -- task
009/requirement B.1 is unchanged, and every attempt still gets exactly one
of those two names) and retries a failed attempt, after a bounded backoff
(`_ESCALATION_DELIVERY_BACKOFF_S`: 60s, then 120s -- 180s total, inside the
PRD's "a few minutes" and its own 300s ceiling), up to
`_ESCALATION_DELIVERY_MAX_ATTEMPTS` (3) attempts in total -- and that
number (3) is also the TOTAL count of real notifier HTTP POSTs an
escalation ever makes (task cure-01-01-3, PRD requirement A.4's own DoD 1),
never a second, independent three-attempt budget stacked underneath it:
each of the 3 outer attempts calls `_notify(text, max_attempts=1)`, which
disables `hat_tools.send_notification`'s own separate task 017/requirement
A.7 retry-once-immediately-no-backoff for this path. The single best-effort
park notification (`_notify_input_event`: the plan-phase gate's park, the
`petition_hold` and `verified_unchanged` parks, and every park's reminder and
timeout message) passes `max_attempts=1` too, with NO outer retry: one POST,
one `notification.sent`/`notification.failed`, never a digest and never
`notification.escalation_undelivered`. Only a `self._notify(...)` call that
names no attempt count (the petition-held notice, the engine's other non-park
notices) keeps `send_notification`'s retry-once: at most two POSTs, one event.
If the LAST attempt still failed, the engine emits one additional, distinct
event,
`notification.escalation_undelivered` (`reason` names the pause reason that
went undelivered) -- the signal that this escalation never reached the
operator at all, not merely that one attempt did not. Neither a failing nor
an always-failing notifier ever delays the hold itself: every site holds the
run (`_park_for_input`; `self.pause()` is the operator's alone) -- and every site but the
commit-secret-scan pause, whose own record is its `commit_secret_scan` event,
emits its `operator_escalation` event -- before delivery is ever attempted, so
the in-memory hold is in force first. For every reasoned site that also means
`status.json` already reads its recorded state and its `pauseReason` before the
first delivery attempt returns: the recorded `state` (with `pauseReason`) is
`awaiting_input` with `inputQuestion`.
The retry belongs to these escalation sites alone. The petition-hold and
unchanged-review parks (v0.38 A.5, B.2) are not escalations and post no digest
(their message is the park's own question text): each makes one
best-effort notification attempt (`_notify_input_event`, `max_attempts=1`), never
retried and never followed by `notification.escalation_undelivered`.
An incurable finding is persisted like every other ladder park, never held in
memory only; its delivery is still retried and still recorded undelivered the
same way. `tests/component/engine/test_escalation_delivery.py` covers the retry, the bounded
attempts and backoff, the undelivered event, that the hold takes effect
regardless, and the incurable park.

**An undelivered escalation is visible on three surfaces without reading
`events.jsonl` (task 005, PRD requirement A.5, #269).**
`engine.state.escalation_pause_markers(run_root, status)` derives, from one
read of `events.jsonl` plus `status`, the three facts every surface carries:
`pauseMarker`, `escalationUndelivered` and `escalationUndeliveredMarker`.
The run counts as still held on its latest escalation in two shapes: a
persisted engine hold (a recorded `pauseReason` beside `state` `paused` or
`awaiting_input`), or an in-memory hold of a 0.35 run directory on an incurable finding -- recorded `state`
still `running`/`starting` (or not yet recorded), the MOST RECENT
`operator_escalation` is that hold's own, and neither an
`iteration.start` nor the `resumed` `log` event `resume()` emits
(`state.RESUMED_LOG_MESSAGE`) has landed since.
`escalationUndelivered` is `True` for exactly as long as the run is paused
in one of those shapes AND that most recent `operator_escalation` was
followed, once `_notify_escalation_delivery`'s bounded retries above were
exhausted, by `notification.escalation_undelivered`, with no LATER
`operator_escalation` since (a fresh escalation cycle resets the flag until
its own retries are exhausted too). `pauseMarker` is task 017's own `⏸
parked for input` for an `awaiting_input` park (its `pauseReason` is the park's
routing key), `⏸ held on <reason> escalation` (`state.ESCALATION_HOLD_MARKER`)
for the in-memory hold of a 0.35 run directory -- whose `pauseReason` is not
task 017's marker reason -- and `""` otherwise. Answering the pause removes both markers at
once: `resume()` (`POST /resume`, `ralphctl unpause`, the hub's `POST
/api/runs/<id>/unpause` proxy (task 006) -- the SAME `/resume` route, no
second unpause mechanism, the abort wind-down; never a ruling, and an
`awaiting_input` run is answered, not unpaused) clears a
persisted hold on status.json synchronously and emits its `resumed` event,
which ends the in-memory hold's derivation too; a restarted episode that
re-enters review over the held approach ends it with its `iteration.start`
(review is dispatched there only for a plan with no blocked task: one that holds
a blocked task is the `unreachable` dead end, §4.6, and is never reviewed).
Three surfaces render `❗ escalation undelivered`
(`state.ESCALATION_UNDELIVERED_MARKER`) right after the pause marker:
`ralphctl status`, on its `state:` line, with `--json` carrying the same
three fields the hub payloads carry, live or on-disk fallback alike; the
hub's runs-list row (`ui_server.run_list`); and the hub's run-detail page
(`ui_server.run_detail`'s own status doc, via `_with_pause_markers`).
`ralphctl runs` carries the same `pauseMarker`. `app.js`'s shared
`stateMarkerSpans` renders whichever of the two marker fields a payload
carries, on both the runs-list row (`runRowStateChildren`) and the
run-detail page's state cell (`stateCell`). A runs-list row whose
container is gone (`containerGone`) still renders both markers after its
`⚠ container gone` marker: the container being gone does not answer the
pause. `tests/component/engine/test_escalation_undelivered_marker.py` covers presence on
all three surfaces while paused-and-undelivered -- for every ladder trigger and a 0.35 run directory's in-memory hold alike -- and absence on all three once the pause is answered, executing
`app.js`'s own renderers in node for both the live and the gone runs-list
row.

Pause takes effect at iteration boundaries only: `pause()` clears an event that
`_gate()` awaits before each iteration, so the running agent finishes undisturbed,
and `resume()` releases it. An operator pause persists `state: "paused"`
and `pausedBy: "operator"` and writes no `pauseReason`; an engine park persists its
state and `pauseReason` on status.json immediately, always as `state:
"awaiting_input"` with `inputQuestion`: `_park_for_input` for the ladder's findings
edges, and `_park_for_commit_secret`, `_park_for_petition_hold` and
`_park_for_verified_unchanged` (and `_park_for_dead_end`) for the four non-findings parks. `resume()` clears that pair back to
`running`/`null` (and `inputQuestion` to `null`) while leaving `approach`
and `phase` alone — nobody typed that pause, so the host has to be able to read
it (§5.2). Interrupt is `SIGINT` to the agent's process group —
the subprocess runs in its own session precisely so the signal cannot hit the
engine — and ends the current iteration and nothing else. Abort is sticky:
`abort(reason)` records the reason, interrupts the agent, and makes
`budget_left()` false from then on, so every phase's existing "out of budget" exit
path unwinds the run to terminal `aborted` with `reason` set. `SIGTERM`/`SIGINT`
to the engine itself become `abort_on_signal(sig)` — the same unwinding, but a
different *termination class* (below). Shutdown follows `on_complete`:
`exit` tears the container down, `idle` keeps the API alive until the container is
stopped or `POST /shutdown` arrives — an explicit debugging opt-in.

**Operator-initiated termination is recorded as such, and is never retried or
resurrected.** Three mechanisms enforce it:

- `abort()` writes `operator-termination.json` *before* the loop unwinds, so a
  container killed mid-abort still leaves the operator's intent on disk instead
  of looking exactly like a crash.
- `classify_fault(operator_abort=True)` can never return `"infra"`, so no retry
  episode fights an operator who asked the run to stop — the agent reports an
  operator `SIGINT` with the same bare error text a provider-side stream abort
  produces, and only this flag tells them apart.
- Host-side auto-resume buckets a run with an **operator-class** marker as
  `operator_terminated` and refuses to resume it.

**A self-inflicted termination is a different class, and is recoverable.** The
marker carries `class`: `operator` when the abort was claimed through
`POST /abort` (`ralphctl abort`, `ralphctl stop`, the hub's button), and
`self-inflicted` when a signal reached the engine with no such request behind it
— the agent `pkill`ing its own supervisor from inside the container being the
motivating case. A process cannot see who signalled it, so the class is decided
by **attribution, not provenance** (`state.TERMINATION_CLASS_SELF`); a marker
with no `class` field at all (every marker written before v0.7) reads as
`operator`, the only default that cannot resurrect a run somebody killed on
purpose. The self-inflicted record also carries `evidence` — the last tool call
before the signal, read back out of `iterations/NNNN/output.jsonl` — and a
`reason` that says all of that instead of a bare `signal 15`, both mirrored into
`status.json`'s `termination` field (§5.2) for every reader that is not
auto-resume. The residual: a raw `docker stop` by an operator who bypassed
`ralphctl` is indistinguishable from a self-inflicted signal and is therefore
resumable.

### 4.7 Tiered provisioning

Task 005/007 gave each hat its own `(model, thinking)` pair -- `model_overrides`/
`models` plus `thinking_overrides` in `job.yaml`, resolved by `JobConfig.
bundle_for(hat)`. Task 012 (#68 half 2) widens that single per-hat bundle into a
per-hat **ladder** of three, so a task can provision above or below its plan's
default without a second model-resolution pathway existing anywhere.

**The vocabulary is exactly three ordinal tiers** (`engine/tiers.py`):
`trivial < normal < hard`. Not configurable in count or name -- "tune the tier
count" is an explicit non-goal. Every hat (`planning`, `worker`, `review`,
`verify`, `reflect`, `router`) has its OWN three-rung ladder; nothing assumes a
relationship between one hat's `hard` rung and another's.

**The hat x tier matrix** is built, not hand-configured: `tiers.
default_host_map(cfg)` widens `JobConfig.bundle_for`'s existing per-hat table
into `{hat: {tier: HatBundle}}` by giving every one of a hat's three rungs that
hat's single already-resolved bundle. A job.yaml naming only `model`/
`model_overrides` therefore collapses cleanly: every rung of every hat's ladder
names the same bundle, and tiering is a no-op rather than an error, with no
special-case branch. An operator who wants a REAL per-(hat, tier) override
names it in job.yaml's `model_tiers` table (§6.2) -- one leaf per rung, keyed
`{hat: {tier: leaf}}` -- or reaches that same table from `start` with the
repeatable `--model-for-tier HAT:TIER=REF` flag (§10.2), which merges rung by
rung over the `--template`'s and the registry's own `model_tiers:` key.
`default_host_map` is still the ONE place that resolves it into the map
`resolve_bundle` actually looks up (task 016's single dispatch call site).
Two display/validation-only readers of the same table exist beside it and
both are pinned OFF that call site by the same guard
(`test_resolver_has_exactly_one_call_site_in_src`): `JobConfig.
provisioning_table` (§6.2) reuses `tiers._apply_tier_table`/`_bundle_from_
leaf` directly (private helpers the guard does not name), and `engine/
llm.py`'s startup route check (§3.1) mirrors the same per-leaf model-ref
logic in its own dedicated helper rather than calling either function --
neither is a second RESOLUTION algorithm, both defer to `bundle_for` for
any rung `model_tiers` leaves unset.

**The bundle carries the hat's harness.** `HatBundle.harness` names the agent
harness the hat runs on (`config.HARNESSES`: `pi`, `claude-code` or `codex`; `pi` is the
default). `JobConfig.harness_for(hat)` resolves it from job.yaml's `harnesses`
map (§6.2): a known hat's own entry, an unrecognised hat name follows
`planning`, and an absent entry is `pi`. `bundle_for` stamps it on every
bundle and every tier rung of a hat shares it: a `model_tiers` leaf never names
its own harness, so a hat's `trivial` and `hard` rungs always run on the same
harness. The loop holds one runner per harness (`LoopSupervisor._runners`) and
dispatches each iteration on `bundle.harness` (`pi`, `ClaudeCodeRunner` for `claude-code`, `CodexRunner` for `codex`; a `claude-code` or `codex` bundle is handed the hat's tool names as `hat_tools`, a `pi` bundle its extension files); the router and the
contract-repair re-ask use `harness_for("router")` and `harness_for(hat)`. A
runner a test assigns to `sup.runner` serves every harness. An interrupt
reaches every registered runner, and each iteration's `meta.json` records
`harness`.

**The resolver is a pure function, not a transition-table entry.**
`tiers.resolve_bundle(hat, effective_tier, host_map) -> HatBundle` does no I/O,
touches no clock, and never reads `JobConfig` itself (only `default_host_map`,
the map's builder, does that, once, by delegating to `bundle_for` rather than
opening a second pathway). Fallback mirrors `model_for`'s own anti-downgrade
rule: an exact `(hat, tier)` rung wins; a hat missing that rung borrows
`planning`'s ladder at the SAME tier (never the cheap tier); a map missing even
that answers with pi's own default. `transitions.TABLE` is deliberately
untouched by any of this (`test_transition_table_carries_no_provisioning_
policy`) -- the table stays about *what happens next*; provisioning is *how*,
applied at the single dispatch call site in `loop.py`'s `run_iteration()`
(task 016), never inside the FSM itself.

**A task carries a tier, plan ingestion is the only place it is set.** Task 013
adds an optional `tier` key beside `priority` in the planner's proposal;
`plan_ingestion.normalize_task_tiers` defaults a missing or unrecognised value
to `tiers.DEFAULT_TIER` (`normal`) and warns rather than rejecting the plan --
an old, tier-naive proposal ingests exactly as it always did. A plan where
every task is annotated `hard` also warns: a uniformly maximal tier defeats the
point of tiering. `tasks.json`'s persisted `effectiveTier` (§5.3) is a SEPARATE,
harness-owned field from the planner's own `tier`: `state.
claim_task_effective_tier` sets it, equal to the baseline, on a task's first
`pending` -> `in-progress` claim; no hat's response contract has a `tier`/
`effectiveTier` property (`additionalProperties: false` refuses one that tries),
so only the harness ever writes it.

**Escalation moves one rung per validation-failed retry, never down.** Task 014:
every `validation-failed` -> `in-progress` re-claim calls `state.
escalate_task_effective_tier`, `tiers.escalate_tier`'s `+1`-capped-at-`hard`
move -- a task already at `hard` stays at `hard`. There is no de-escalation
path at all (requirement G), which is true by construction rather than by
caller discipline: the only functions that write `effectiveTier` either claim
the baseline once or move it up. The moment a validation verdict comes back
negative for a task already at `hard`, `state.
mark_tier_ladder_exhausted_if_at_top` records `tierLadderExhausted: true` on
the record -- a distinct, queryable fact ('this task has spent its whole tier
ladder and still failed') feeding the stagnation guard, and once true it never
clears. An infra-fault re-entry that had already escalated the tier hands the
pre-escalation tier back (the same refund reasoning as an infra-retry's
iteration refund) rather than charging the task for an attempt that never ran.

**Verify provisions one rung below the work it checks; the run-ending verify
never economises.** Task 015 (decision 7/8): a per-task verify/review dispatch
runs at `state.task_verify_tier(task)` -- `tiers.step_down_tier` applied to the
task's CURRENT effective tier (post-escalation), floored at `trivial`. The
run-ending verification that decides whether the run itself goes terminal
(`_review_verdict`, the ordinary run-ending call -- v0.24 task 015/E.1
retired its off-budget `_maybe_grace_review` twin) always provisions at
`tiers.TOP_TIER`
(`state.run_level_verify_tier()`) regardless of any task's tier -- there is no
task in hand to read one from, and the exit gate is never a bottom-rung rubber
stamp. Every hat with no task in hand at all -- `planning`, `reflect`, and the
router's own call -- keeps its static half-1 role: `tiers.DEFAULT_TIER`,
unaffected by any task's tier in the plan.

**Spend is broken down by tier too.** Task 017 folds the tier a dispatch
provisioned at into `usage.byTier` (§8.6, §9.3) alongside the existing
`byPhase`/`byApproach` buckets, each entry also carrying a plain `iterations`
count -- so a run's cost can be read "how much did escalating this task cost"
as directly as "how much did the review phase cost". `taskEffectiveTier` (task
019, the highest `effectiveTier` any task in the plan currently carries) is
published on the hub/`ralphctl runs` row precisely because the fact that
escalation happened at all is otherwise invisible outside a task's own detail
view.

Model-resolution history: task 006 retired the earlier `model_strategy`/
`fast_model` phase->tier PRESET table (`quality-first`/`cost-optimized`/
`balanced`) that predates this mechanism entirely -- see §6.2 and §7.2 for that
migration. The two are unrelated other than by name: the retired presets chose
a model per PHASE from a fixed three-name vocabulary; this tier system chooses
a `(model, thinking)` BUNDLE per `(hat, tier)` cell from whatever the job's own
`job.yaml` configures, with the effective tier itself moving under a task's own
validation history.

### 4.8 The PRD brief

A worker sees one task's title and success criteria; the PRD is named only by
its path under `## Job context`. Since v0.40.2 the engine also gives the
**worker** (cure workers included), **task-verify** and **steer** hats a short,
machine-written summary of the PRD, so a task is done and checked the way its
requirement means it, and points them at the full PRD whenever the slice is not
enough (`engine/prd_brief.py`).

- **Written by the `brief` hat**, a tenth `MODEL_HATS` entry configured like the
  router: `model_for("brief")` resolves `brief_model` (`JobConfig.brief_model`,
  env `RALPHD_BRIEF_MODEL`, `job.yaml` key `brief_model`), then
  `model_overrides["brief"]`/`models.brief`, then whatever `model_for("router")`
  resolves (§4.1's four rungs). `harness_for("brief")` is the `harnesses.brief`
  entry, else the router's harness (`ralphctl start`, which writes every hat
  into `harnesses:`, gives `brief` the router's resolved entry unless the
  registry, the template or `--harness-for` names `brief`); `bundle_for("brief")` takes
  `thinking_overrides["brief"]`, else the router's entry, but like the router's
  own call the brief's side call passes no thinking or effort setting to the
  runner (the harness default applies). The registry and
  template `models:`/`harnesses:` keys, `--model-for`/`--harness-for`,
  `spend_caps` hat names, the route check (`check_hat_routes`) and the `ralphctl
  status` provisioning table all accept `brief` because they iterate
  `MODEL_HATS`.
- **One side call per PRD content.** The cache key is the SHA-256 of the file
  `state.prd_path` names (`composite-prd.md` when written, else `prd.md`; so a
  replan's composite PRD gets a fresh brief). `LoopSupervisor._ensure_prd_brief`
  is called by the step handlers, before the phase's own spend-cap check in
  `run_iteration` (which never makes the brief itself): `_verify_task` before
  its attempts and `_step_generic_hat` for `steer` call it BEFORE their own
  budget, abort, deadline and pause checks; `_step_worker` calls it once a pass
  is certain to dispatch (after every archive, replan, review or no-task exit)
  and, when a side call ran, takes the pass's checks again (`_gate`, the budget,
  pending steering) and gives the pass's `in-progress` claim back if it then
  leaves. An abort, a stop, a pause, the deadline or a `steer --now` that lands
  while the brief runs is seen before any hat is dispatched or charged,
  steering that arrives meanwhile is in the steer pass's delivered set, and the
  brief's own spend can trigger the phase's clean spend-cap refusal. When `prd-brief.json`
  does not record `status: ok` for the current hash it asks the brief hat
  through `_run_side_call(..., full=True)` (`_ask_brief`): no iteration slot, bounded by
  `brief_timeout_s` (`RALPHD_BRIEF_TIMEOUT_S`, default `300.0`, `GET /config`'s
  `budgets.briefTimeoutS`) and by the workers' startup window
  (`infra_startup_timeout_s`), usage into `usage.byPhase["brief"]`, spend into
  the `brief` hat's counter and `total` and held to their caps (§4.5),
  transcript at `artifacts/brief/NNNN.jsonl`. The call is text-only: its cwd is
  an empty scratch directory (`artifacts/brief/NNNN.cwd/`, removed afterwards),
  never the workspace, and the runner is asked for no tools (pi `--no-tools`;
  claude-code no tools and one turn; codex, which cannot drop its shell, its
  read-only sandbox). The prompt is the builtin `prd_brief.md`
  template (replaceable by mount only, §6.4) followed by the PRD text. The answer
  is written to `<run-dir>/prd-brief.md`, and `prd-brief.json` records
  `{sha256, prd, model, ts, status: "ok", words}`; the event is
  `prd_brief.generated` (`model`, `words`, `sha256`, `prd`).
- **Fail-open.** Only a clean exit counts: a call that timed out, was
  interrupted, exited nonzero or with no exit code, or reported an in-band error
  is a failure whatever text it left behind. Such a call, an exception from it,
  an empty answer or one under 100 words writes `prd-brief.json` with `status:
  "failed"`, a `reason` and `retryable`, emits `prd_brief.failed` (`model`,
  `sha256`, `reason`, `retryable`), and the prompts go without the section. A
  content failure (an answer that is empty or short, a call that ran and ended
  badly, an exception) spends the hash's attempts in this engine process at
  once. A call fault the next dispatch may not meet again (the engine's fault
  verdict is infra, rate limit or signal, or an operator interrupt cut it) is
  asked again at the next brief-phase dispatch, at most three times per hash per
  process; `retryable` is true while another attempt remains. A later process
  (a resume) tries a failed hash again. A spend-cap refusal is not a generation
  failure: it propagates and the run takes the spent cap's outcome exactly as
  for a router call.
- **Injection.** `build_prompt` adds `## The big picture: PRD brief` just before
  `## Job context` in worker, task-verify and steer prompts only (never planning,
  review, plan_review, verdict_gate, reflect, or the router's questions): a
  hat-specific instruction block (orientation, not the contract; open the full PRD
  when a criterion is ambiguous, on a retry, or when the change touches a shared
  surface; the full PRD wins over the brief and operator steering outranks both),
  then `### PRD brief` and the brief with its `### ` headings demoted to `#### `.
  A missing, failed or stale brief adds nothing.
- **Opt-out.** `prd_brief: true` is the default; `job.yaml` `prd_brief: false`
  or `ralphctl start --no-prd-brief` turns the whole feature off (no side call,
  no section). `resume` never rewrites the key, so resuming a run started before
  v0.40.2 (no `prd_brief` key in its `job.yaml`) turns the brief on.

## 5. Data model

Everything about a run lives in two host directories: `~/.ralphd/runs/<run-id>/`
(mutable run state, mounted into the container as `/run/ralphd`) and
`~/.ralphd/configs/<run-id>/` (the start config, mounted read-only as `/config`).
Both hold plain files — JSON, JSONL and Markdown — readable with `jq` and a text
editor, with no database and no running server needed to interpret them. Every
JSON write is atomic (`atomic_write`/`atomic_write_json`: temp file in the same
directory, then rename), so a reader never sees a partial document and a crash
never leaves a truncated one; `events.jsonl` and the iteration transcripts are
strictly append-only.

### 5.1 Run directory

```
~/.ralphd/runs/<run-id>/
├── status.json              # the run's whole live state (§5.2)
├── tasks.json               # agent-readable VIEW of the plan and every task's status
│                           #   (§5.3); the AUTHORITATIVE copy moved OUT of the run
│                           #   dir entirely, to <config>/<run-id>/record/tasks.json
│                           #   (task 004, requirement B, #202) -- this file is
│                           #   refreshed from it on every write but is never itself
│                           #   read by the engine
├── events.jsonl             # append-only lifecycle log, monotonic ids (§5.4)
├── prd.md                   # the PRD exactly as handed to `ralphctl start`
├── composite-prd.md         # PRD + previous-approach history (§4.2), when written
├── prd-brief.md             # the brief hat's summary of the current PRD (§4.8), when generated
├── prd-brief.json           # its cache record: {sha256, model, ts, status, ...} (§4.8)
├── notes.md                 # the agent's cross-iteration handoff notes
├── standing-rules.md        # harness-pinned copy of notes.md's "## Standing rules" block (§4.3)
├── review-findings.md       # the reviewer's unmet-requirement list, when rejected
├── review-findings.json     # the same findings, structured: severity/curable/clause/evidence, plus cured_when/invalidates (task 001, #110; task 031, #171)
├── review-verdict-early.json # review's own early-verdict checkpoint (task 025, requirement H.1/H.4, #264): {approach, verdict, reason (capped), findingsPath, recordedAt}, written atomically by the `record-verdict` tool THE MOMENT review calls it, replaced (never appended) on every refinement, so it survives a SIGKILL of the review iteration that wrote it
├── debt.json                # the debt ledger: verifier notes on a form-met-substance-missed clause, appended by `RunDir.record_debt` (task 006, requirement A.3, #155)
├── debt.md                  # the same ledger, rendered for a human, open then resolved (task 006, requirement A.3, #155)
├── verdict-gate-findings.md # verdict_gate's own free-markdown findings, when it rejects (task 019, requirement D.4, #125)
├── verdict-gate-findings.json # the same findings, structured with per-finding authorship, plus cured_when on every curable blocking finding (task 019, requirement D.4, #125; v0.42 A.1)
├── petition-adjudications.json # run-scope CONFIRMED impossibility-petition adjudications, survives approach archiving (task 011, requirement C.3, #112)
├── petitions.md             # RUN-scope impossibility-petition filings/adjudications, never a workspace file (task 065, requirement N.6, #150)
├── approach-metadata.json   # engine-owned per-approach judge verdicts: review/verdictGate, each with explicit blocking+residual arrays, written as the judge runs, survives approach archiving (task 035, requirement B.1)
├── cure-lineage.json        # run-scope, disk-backed ledger appended for every `state.insert_cure_tasks` caller that inserts at least one cure task -- a granted cure pass or a REFUTED-petition remedy insertion alike -- one entry per call (except a remedy insertion whose cures sit in more than one plan phase, which appends one entry per donor phase, each with its own `planPhase`; PRD v0.43 A.6), its own findings-to-cure-task-id map, `kind` (`"granted"` or `"remedy"`, cure-01-01/VG-01: only a `"granted"` entry is a genuine cure pass, and confirmation review, its listed ids and its targeted-root set all key on the most recent one of those, never a later `"remedy"` entry) and pre_cure_head, survives approach archiving and a resume (v0.27 requirement B.5 foundation, #274)
├── vigilant-verified.json   # legacy (pre-0.9) record: folded by the migration, deleted unless the fold is uncertain
├── operator-termination.json # the operator's abort/stop intent (§4.6), when recorded -- archived on resume (below), never carried forward
├── auto-resume.json         # host-side crash-loop guard bookkeeping
├── api.port                 # the TCP port the engine API is bound to (decimal digits and a newline), written atomically once the socket is listening; with `RALPHD_PORT=0` the only report of the kernel's choice (§9.1)
├── host.json                # host-side container/registry metadata
├── .tasks-last-good.json    # last `tasks.json` that parsed; written only on a failed read (§5.3)
│                           #   (the AUTHORITATIVE task record is NOT in the run dir:
│                           #   task 004 moved it to <config>/<run-id>/record/tasks.json,
│                           #   bind-mounted at /var/lib/ralphd/record — §5.1.1)
├── .api-token               # the run's API bearer token, mode 0600
├── .lock                    # exclusive flock held by the live engine; holds its pid
├── steering/
│   ├── NNN-<name>.md        # one operator steering message
│   ├── .consumed.json       # names already actioned by an iteration
│   └── .ledger.json         # per-message ledger: consumption + the steer hat's settlement claim (§4.6)
├── waivers/
│   └── NNN.json             # one operator WAIVER (v0.36, #304): {clause, finding, judge, ts, note},
│                           #   bound to a PRD clause, never a task id; untouched by an approach
│                           #   archive or a replan, listed in the review, verdict-gate and
│                           #   planning prompts as authoritative (§4.2)
├── rulings/
│   └── NNN-<name>.md        # one operator RULING (task 013, v0.23 requirement A.2, #224) --
│                           #   `ralphctl rule --file`/`POST /rule`/the hub textarea, keyed to
│                           #   `_review_rejection_signature`, never a task id (§4.6 below);
│                           #   deliberately under the run root, NOT `config_root`/`amendments/`
│                           #   (§13.4) -- a `POST /rule` handled in-container needs write access
├── iterations/
│   └── NNNN/                # one iteration (§5.5)
│       ├── meta.json        # what ran, how it ended, what it cost
│       ├── prompt.md        # the exact prompt the agent was given
│       ├── output.jsonl     # the agent's raw NDJSON transcript
│       ├── output.claude.jsonl  # claude-code only: the scrubbed raw SDK stream; nothing reads it
│       ├── output.codex.jsonl   # codex only: the scrubbed raw Codex events, unwrapped; nothing reads it
│       └── attempts/NN/     # earlier attempt(s) at this same number, archived on resume (§5.5)
├── approaches/
│   └── NN/                  # archived tasks.json/notes.md/review-findings.md
├── previous-endings/        # superseded episodes' operator-termination markers, archived on resume (task 005, #173, §5.2)
│   └── NN-operator-termination.json # NN is the matching `previousEndings` entry's 1-based position
└── artifacts/               # agent-produced deliverables; reflection/ for §4.1
```

Everything above is engine-written except `host.json`, `auto-resume.json` and
`.api-token`, which `ralphctl` writes on the host; `operator-termination.json` is
written by whichever side recorded the intent (its `source` field says which).
`steering/`, `iterations/`, `approaches/` and `artifacts/` are created when
`RunDir` is constructed, so they exist even for a run that never got anywhere.

The engine holds an exclusive non-blocking `flock` on `.lock` for its whole
lifetime and writes its pid there. A second engine over the same run dir fails to
start with a distinct exit code rather than corrupting the state; because it is
an flock, a `SIGKILL`ed engine leaves no stale lock behind.

#### 5.1.1 The record mount — where the authoritative tasks.json lives

**Not in the run directory** (task 004, requirement B, #202). `ralphctl
start`/`resume` bind-mount a mode-0700 host directory,
`cli.main.task_record_dir(run_id)` (`<config>/<run-id>/record/`), at the fixed
container path `privsep.DEFAULT_TASK_RECORD_DIR` (`/var/lib/ralphd/record`,
overridable with `$RALPHD_TASK_RECORD_DIR`), and `RunDir.write_tasks()` lands
`tasks.json` there — root-owned 0600 inside a root-owned 0700 directory under
the uid boundary, re-asserted on every write
(`privsep.write_protected_tasks_json`). `RunDir.read_tasks()`/
`read_tasks_result()` read only that copy, through the same momentary root
re-raise the write uses; the run dir's own `tasks.json` is the agent-readable
VIEW every other reader uses (§5.3).

Why not a protected subdirectory of the run dir, which is where this record
first moved: a directory entry is gated by its PARENT, and the run dir is
agent-owned by construction (the agent writes `notes.md`, `artifacts/` and
every iteration record into it), so a dropped agent child could rename a
root-owned `.tasks-protected/` aside and plant its own in its place —
requirement B.1 asks for **every ancestor entry on the path**, not only the
file. `/var/lib/ralphd` is root-owned 0755 in the running container — created
by the docker daemon as it materialises this very mount point, not by an image
layer (task 019 measured it absent from both `python:3.12-slim-bookworm` and
the job image) — so nothing on the
record's container path is modifiable at the agent uid; the host directory
behind the mount lives under `config_root()`, bind-mounted READ-ONLY at
`/config`, so no agent-writable path aliases it either. It still survives a
`resume`'s fresh container (it is a host directory), `remove_run_state`
already deletes `config_root(run_id)` so `ralphctl rm --force` and the hub's
`DELETE /api/runs/<id>` take it with the rest of the run's state, and
`privsep.release_protected_tasks_dir` hands it back to the agent uid at the
engine's own shutdown funnel so those unprivileged deletes can; a start whose
record migration is blocked runs `privsep.release_unseeded_record_mount`
instead, which hands back only an empty mount and leaves any directory holding
the record as it found it. A run dir
created before this move is lifted into the mount once, at engine startup,
by `privsep.migrate_task_record()` — before the API listens and before any
iteration exists — and the superseded copy is removed rather than left as a
second, agent-writable source of truth. With no mount at all (a `ralphctl`
predating this task, or the test suite's own unprivileged engine) the record
degrades back to `privsep.legacy_protected_tasks_dir()` inside the run dir.

### 5.2 status.json

The single answer to "what is this run doing". One document, patched field by field
(`update_status()` reads, merges, rewrites, and always refreshes `updatedAt`).

| field | type | meaning |
|---|---|---|
| `runId` | string | the run id |
| `engineVersion` | string | v0.21 requirement F.4 (#159/#194, task 030) -- the running engine's own `ralphd.__version__`, written unconditionally by `LoopSupervisor._record_engine_version` at every process start (the same "once per process start" placement as the drift check and the notifier-configured check below it), alongside the matching `run_record.ENGINE_STARTED_EVENT` startup event. Distinct from the drift check just below: this one names the ENGINE's own version and fires on every run, drift or not; `_check_workspace_version_drift`'s `workspace_version_mismatch` event names the WORKSPACE's own version and fires only on a mismatch |
| `workspaceVersion` | string | v0.21 requirement G.3 (task 035) -- the workspace's own `__version__` literal, persisted by `LoopSupervisor._record_workspace_version` once per process start whenever that literal is READABLE at all, whether or not it matches the running engine's, so a hub run page can show both this run's engine version and the version of the workspace it is executing without scanning the raw event log itself. Absent only when the workspace names no version (a pre-literal checkout, one mid-edit), i.e. its absence means "not knowable here", never "equal to `engineVersion`". Deliberately a WIDER condition than E.3's `workspace_version_mismatch` event (task 017), which still fires on a mismatch alone |
| `state` | string | `starting` \| `running` \| `paused` \| `awaiting_input` \| `finishing` \| `exhausted` \| `succeeded` \| `failed` \| `aborted` (task 012, #56 adds `finishing`: the outcome is settled, the post-terminal `reflect` iteration has not run yet -- see §12.2; v0.18 task 036, #142, adds `paused`, which since v0.36 requirement A is the operator's alone -- `ralphctl pause` / `POST /pause`, recorded with `pausedBy` below; the engine never enters it; v0.36 adds `awaiting_input`: the engine is asking the operator about a judge's findings -- `inputQuestion` below carries the question, §4.1; v0.36 requirement G adds `exhausted`: the one budget hold, resume-eligible, never a member of `TERMINAL_STATES`, with `exhaustedBudget` naming the budget -- §4.5) |
| `schemaVersion` | int | run-dir schema this state was written under (§5.7) |
| `health` | string | `ok` \| `degraded` — degraded while sitting out an infra outage |
| `infraWait` | object \| null | the backoff wait in progress: `since`, `attempt`, `error`, `phase`, `nextAttemptAt`, `waitedS`, `budgetS`, `remainingS`; `null` whenever nothing is being waited on |
| `infraWaitTotalS` | float | cumulative seconds this run spent in infra backoff waits |
| `rateLimitWait` | object \| null | the rate-limit wait in progress (§8.4): `type` (the provider's `rateLimitType`), `resetsAt` (ISO; the window's reset, or the 15-minute re-probe), `since`; `null` whenever no rate-limit wait is in progress |
| `rateLimitWaitTotalS` | float | cumulative seconds this run spent waiting for rate-limit windows to reset (§4.5); absent until the first wait, seeded from `status.json` at startup so it survives `resume` |
| `rateLimitMaxWaitS` | int | the rate-limit wait ceiling an operator set in flight (`PATCH /config/budget` `rateLimitMaxWaitS`, §8.4); absent until then, and seeded into `rate_limit_max_wait_s` at startup when above `job.yaml`'s value |
| `pausedTotalS` | float | cumulative seconds credited back for operator pauses (v0.14 requirement P, #95, task 016) -- the pause twin of `infraWaitTotalS` above, published beside it; absent (read as `0`) for a run that has never been paused, and seeded from `status.json` at startup so it survives `resume` |
| `planReviewRevisions` | object | `{"<approach>": <count>}` -- per-approach peer plan-review revision counter (v0.14 requirement K, #101, task 018); absent for a run with `peer_plan_review: false` (the default) or one whose plan was never objected to |
| `planReviewApproved` | object | `{"<approach>": true}` -- per-approach marker that the peer plan review let this approach's plan proceed (an `approved` verdict or the revision bound being reached), written by `_step_plan_review` (#161); a resume reads it (or any task past `pending`) to skip re-entering `plan_review` over a plan that is already being worked, since a revision re-ingests a proposal with every status reset to `pending`. Absent for a run with `peer_plan_review: false` or one whose plan review has not spoken yet |
| `workerSplitProposals` | object | `{"<approach>": <count>}` -- per-approach running total of tasks an accepted worker `proposed_tasks` split proposal has inserted (v0.14 requirement N, #102, task 021); compared against `worker_split_budget_per_approach` (default `3`) before a further proposal is accepted; absent for a run that has never had one accepted |
| `midPlanReviewEpisodes` | object | `{"<approach>": true}` -- per-approach mid-plan review episode marker (v0.24 requirement K.2, #169, task 022), written strictly BEFORE the episode's own `run_iteration` call is awaited (at dispatch), so an episode killed mid-flight by a crash, an interrupt or the job deadline still counts as spent and a resumed process never re-runs the ONE episode an approach is entitled to; the episode runs once the declared fraction of the plan has already reached terminal-success, scoped to those requirements, opening a cure task per blocking finding through the existing cure machinery. Absent for a run with `mid_plan_review: false` (the default) or one that has not yet reached the declared fraction |
| `midPlanReviewSuppressedPhased` | object | `{"<approach>": true}` -- per-approach marker (v0.43 requirement A.5) that `mid_plan_review.suppressed_phased` was already emitted for that approach, written before the event so a restart never repeats it. Written for every approach whose plan declares phases, with `mid_plan_review` on or off; absent on an unphased plan |
| `preReviewGate` | object | v0.43 requirement A.3: `{"<passId>": {"approach", "judge" (`review` \| `verdict_gate`), "planPhase" (phase passes only), "cureTaskIds", "state", "exitStatus", "timedOut", "outputTail"}}`, one record per granted cure pass of the final review, a phase review or the peer verdict gate, written only with `pre_review_gate_cmd` set (`LoopSupervisor._register_pre_review_gate`, from the three places that take such a pass; a mid-plan review's pass and a petition remedy open none). `cureTaskIds` lists only the pass's own cure tasks -- the keys of its `cure-lineage.json` entry (`pre_review_gate.pass_cure_task_ids`) -- never a sweep, retake or evidence record the insertion reopened, so those run after the gate. `heldTaskIds` (only when there are any) names those reopened tasks: while the record is open they and every sweep task are not selected, and no phase review or confirmation review is dispatched (`pre_review_gate.held_task_ids`). `state`: `pending` waits for the pass's surviving cure tasks and their replacements to settle (a cure a replacement names in its `supersedes`, or a `skipped` one, no longer counts, a chain of replacements is followed through every link to its newest one, and a forced split's `splitFrom` children count in their `superseded` parent's place; a cure left `failed` with no replacement never settles, so the record stays open and the pass parks without running the gate or dispatching the confirmation until the plan is repaired); `running` is the gate episode (a run that stopped inside it finds it still `running` and runs the gate, or the rerun, again); `repair` is a first run that failed: the engine inserted the pass's one repair task, named by `repairTaskId` (written before the task lands; a resumed run inserts it if the plan lacks it), and the record stays open until the worker completes it and the engine's rerun of the gate ends the episode; `passed` / `failed` end it (`exitStatus` is `null` on a timeout, `outputTail` -- redacted, at most 4,000 characters -- only on a failure, that of the last run; `rerunResult` -- `exitStatus`, `timedOut`, `outputTail` -- holds a rerun's result from its end until the repair task's verdict and the end state are applied, so a resumed run applies it instead of rerunning); `replaced` was taken over by a later pass of the same scope before it ended |
| `workerRepointUpdates` | object | `{"<approach>": <count>}` -- per-approach running total of EXISTING tasks an accepted worker `proposed_task_updates` re-point has moved (#209 defect 7); compared against `worker_repoint_budget_per_approach` (default `3`) before a further batch is accepted, and refused whole rather than partially once that would be exceeded; a separate counter from `workerSplitProposals` above because a re-point inserts nothing. Absent for a run that has never had one accepted |
| `progressBudget` | object \| absent | `{taskId, used, budget}` -- the in-progress task's own progress budget (v0.20 requirement A.3/A.4, #156, task 013): a corroborated `no_verdict` on task `taskId` spends `used` against `budget` (`estimatedIterations + 2`, default 1), resetting to `1` the moment a DIFFERENT task's claim is corroborated. Absent until the first corroborated progress claim; `health` is never touched by writing it (progress is not infra). `ralphctl status`, `ralphctl tasks` (a ` (progress budget N/M)` suffix on the NAMED task's own row, only while that task is still `in-progress`) and the hub's task row (a `budget N/M` pill, same gating) all render it |
| `phase` | string \| null | the phase running now; `null` between phases and once terminal |
| `iteration` | int | the current (raw) iteration number |
| `iterationsUsed` | int | charged iterations: raw attempts minus infra and steer refunds (task 014, #98) |
| `iterationsRefunded` | object | the run's earned refunds, `{infra, steer, adjudication}` — the counters `budget_left()` subtracts, persisted here so they survive a resume (§8.4); absent (read as zeroes) until the run earns its first refund. v0.24 task 015 (requirement E.1, #169) renamed this object's third key from `grace` (the retired off-budget grace review's own bucket) to `adjudication` (the midrun petition-adjudication episode, task 014/F.1, that inherited its refund shape); a pre-v0.24 run dir's persisted `grace` key is read as history, never migrated |
| `iterationsBudget` | int | the current iteration budget, including in-flight top-ups |
| `currentIteration` | object \| null | `{number, phase, model, startedAt}` while an iteration runs, or `{phase, note}` while retrying after an infra fault; `null` otherwise |
| `approach` | int | the approach running now |
| `maxApproaches` | int | configured approach ceiling, so every surface can render `approach 2/3` rather than a bare number |
| `model` | string \| null | the model reference the run's iterations actually reported, `provider/model`; `null` until an iteration observes one |
| `modelRaw` | string \| null | the provider's own id when it differs from the resolved reference (a gateway-local spelling); `null` when it does not |
| `verdict` | string \| null | `verified` \| `verified-with-residuals` \| `unverified` \| `unreviewed`; `null` until terminal, and also the value while `state` is the non-terminal `exhausted` hold (a budget exhaustion does not end the approach terminal, see §4.5) -- `verified-with-residuals` (task 012, requirement D.3) is review's own VERIFIED edge written instead of plain `verified` when the settled findings channel carries at least one `severity: "residual"` finding (`LoopSupervisor._review_success_verdict_label`), so a clean approach still reads `verified`; `unverified` is the ordinary negative (review ran and rejected with no approach/budget left, or the run was aborted). A deadline that lands mid-review (self-loop exhaustion) used to write `unreviewed` here too; v0.24 task 009 (requirement B.2, #169) carved that case out to carry `null` instead (`reason` still reads `"deadline during review"`), because the run is resumable and a resumed review may still render a real verdict -- `unreviewed` is written by exactly THREE cases, all in `_finish_tail_unverified` and all reached only when the iteration/wall-clock budget is ALSO exhausted at that point: (a) review ran to completion and its own contract ladder never got a readable verdict claim out of the hat (`LoopSupervisor._review_contract_unrepaired`, GH #209 defect 2), so `reason` reads `"review never produced a parseable contract payload; no verdict was ever scored"` (or names the spent outage budget), since a run with budget left instead retries review -- its `judge_retry_max` judge retries first, then under the infra outage budget (v0.36 F.3) -- and ends `unreviewed` the same way once that budget is spent; (b) #300: review rendered `verified`, but the peer verdict gate produced no verdict at all across its first attempt and every `judge_retry_max` retry (`output_truncated` or `empty_reply`, `LoopSupervisor._park_judge_no_verdict`, §8.4), so `reason` names the gate (`"verdict_gate: no verdict: output truncated, and no budget or wall clock remained to ask again; review's verdict is unchanged and no rejection was recorded"`, or `no verdict: empty reply`), since a run with budget left instead retries the gate under the infra outage budget (v0.36 F.3), and ends `unreviewed` the same way once that budget is spent. and (c) #300: the review hat itself produced no verdict (`stopReason: length` with no text, or an exhausted contract ladder of empty replies, on its first attempt and every `judge_retry_max` retry, `LoopSupervisor._park_judge_no_verdict`, §8.4), so `reason` names review (`"review: no verdict: output truncated, and no budget or wall clock remained to ask again; no rejection was recorded and the recorded review verdict is unchanged"`), since a run with budget left instead retries review under the same outage budget, ending `unreviewed` once it is spent. In cases (b) and (c) the recorded review verdict is left as it is and `gateRejectionEnding` reads `"no_verdict_output_truncated"`: this `unreviewed` is a judging hat's silence, never a rejection. Either way `reason` is not a real rejection reason, and neither writer overrides an actual operator abort (which keeps `unverified`) |
| `pendingTerminalState` | string | present only while `state` is `finishing`: the terminal state this run is going to become once the reflect window closes (§12.2) |
| `reason` | string | why a non-succeeded run ended, including the `exhausted` hold's own note (§4.5); **episode-scoped** like `endedAt` |
| `faultClass` | string | v0.41 requirement H.3: present only on a run that ended on an engine-level infrastructure fault; `"record_write"` when the protected task record could not be written after one repair and retry (state `aborted`, resumable). Episode-scoped: absent on a resumed run |
| `exhaustedBudget` | string | present only while `state` is `exhausted`: `iterations`, `time` or `approaches`, the budget that ran out, for which `ralphctl resume` needs a top-up of exactly that budget; or (v0.39, #321) `spend:<hat>`, `spend:<provider>`, `spend:total`, `spend:<hat>:approach` or `spend:<provider>:approach`, the spend cap that was spent (an overall cap on a hat, the overall `total` cap, a per-approach cap on the last approach), for which `ralphctl resume` is refused, naming each cap still spent with its spend, until `ralphctl budget <run> --spend` or `--spend-approach` lifts it (§4.5, §10.4); no `--iterations`/`--timeout`/`--approaches` top-up lifts it; removed when the run resumes |
| `ending` | string | present only on a run that ended `failed` for a named structural cause rather than a verdict (v0.36 requirement F). `"unschedulable_task_graph"`: a second `dependsOn` cycle or unresolvable edge on the same approach, after the uncharged replan the first one took (§4.2). The rate-limit-ceiling ending: the rate-limit waiting ceiling was reached (§4.2, §8.4); `ralphctl resume --rate-limit-wait +N` resumes it. The refusal ending: the provider refused an iteration (§4.2, §8.2); fix the LLM profile or credentials (`PUT /config/llm`), then `ralphctl resume`. The identifier table in the compatibility text below spells both values. Cleared when a new episode starts (`ralphctl resume`). Absent otherwise |
| `graphFaultApproaches` | array | `[<approach>, ...]` -- the approaches that already took the uncharged graph-fault replan (v0.36 requirement F.2, §4.2), written by `_self_heal_graph_fault` so a fresh process sees it: a second graph fault on an approach listed here ends the run `failed` with `ending: "unschedulable_task_graph"`. Absent for a run that never had a graph fault |
| `termination` | object \| null | present only for the CURRENT episode, and only once it was told to stop: `{class, action, at, signal, reason, evidence}`, where `class` is `operator` (someone asked through `POST /abort`) or `self-inflicted` (a signal reached the engine and nobody claimed it — §4.6). `evidence` is the last tool call before the signal (`{iteration, tool, args, transcript}`) or `null`. Task 005 (#173): a resume that opens a fresh episode folds the SUPERSEDED episode's `termination` into the matching `previousEndings` entry (below) and **removes the top-level key outright** (not `null`: a presence test is how consumers ask "was this run told to stop?"), so a run stopped by an operator and then resumed into a clean ending carries no `termination` key at all, and a `--json` consumer/the hub/any future classifier reading a terminal run's `termination` is reading the CURRENT episode's own record, never a stale one two episodes old |
| `reflect` | object | `{ok, error, endedAt}` — the post-terminal reflect phase's own verdict; `error` is `null` when it produced a report, and a failure also leaves `artifacts/reflection/FAILED.md`. `ok: null` with `{attempted, skipped}` instead means the engine itself withheld or cut the attempt -- a signal was already taking the engine down, a spent cap on `reflect`/`total` refused the dispatch (`attempted: false`), or a live spend interrupt stopped it (`attempted: true`, §4.5) -- so the phase produced no verdict and no tombstone was written (§8.4) |
| `unconsumedSteering` | array | steering files still pending at the terminal write |
| `steerSettled` | object \| null | the most recent `steer` hat iteration's own `settled` claim: `{settled, at, notes}`; `null` until the first `steer` iteration runs. `settled` is a harness-observable fact SEPARATE from `done` (task 013, requirement I, #98) -- it means only "the hat processed this iteration's pending steering message(s) and applied its changes to the plan", never a claim about whether the tasks it inserted or changed will pass. That verdict is read off those tasks' own `status` plus their `origin: "steer"` marker (`tasks[].origin`, §5.3) -- the exit gate (R11 below) waits on THAT, never on this field |
| `deadlineBeatVerdict` | object \| absent | present only on a `failed`/`unverified` terminal write where every task was done, `COMPLETE` was already honoured, and review never rendered a verdict because the deadline took the last attempt (v0.10 requirement B, #72): `{deadline, completeHonouredAt}`, naming the wall-clock deadline and the `ts` of the honoured `COMPLETE` event -- see §4.2 |
| `onComplete` | string | `exit` \| `idle` |
| `usage` | object | token and cost totals, plus `byPhase`, `byApproach` and `byTier` buckets |
| `spend` | object \| absent | v0.39 (#321): the spend counters, `{overall: {<hat>: usd, total: usd}, byApproach: {"<n>": {<hat>: usd, total: usd}}}`, in dollars. See §8.6 "What counts as spend". Absent on a run with no finished iteration; a run dir from 0.38 gets it rebuilt at engine start. v0.40 (#325) adds a sibling `providers: {overall: {<provider>: usd}, byApproach: {"<n>": {<provider>: usd}}}`, the same spend per provider (the provider of the iteration's `model`); a 0.39 `spend` has none and gets it rebuilt from the iteration records' `model` |
| `spendWarned` | array of strings \| absent | v0.39 (#321): the spend caps already warned about (`spend.warning`, §4.5), one string per cap and approach (`<level>[:<approach>]:<hat>:<cap>`), so a resumed run does not warn twice. Absent until a cap first reaches 80 % |
| `budgetWarned` | array of strings \| absent | the run budgets (`iterations`, `deadline`) that were near at the last iteration boundary and have been warned about (`budget.warning`, §5.4), so each crossing warns once, also across a resume. Absent while empty |
| `createdAt` | string | UTC ISO-8601, first status write |
| `startedAt` | string | when the loop entered `running` in the CURRENT episode; each episode rewrites it |
| `firstStartedAt` | string | optional; when the run's first episode entered `running`. Written once and never rewritten by a later episode. An engine that resumes a run lacking it writes the run's earliest recorded start (the earliest of the first `events.jsonl` line as the engine found it, every `previousEndings[].startedAt` and `startedAt`, read before the history is trimmed to its cap), or no `firstStartedAt` at all when none is on record, never its own or another later episode's start; absent on a run recorded before the field existed and not yet resumed |
| `endedAt` | string | this **episode**'s terminal write, reset when the next episode enters `running` (see "Ending fields are episode-scoped" below), so it can never predate `startedAt` and a terminal run's value is exactly what its final episode wrote |
| `previousEndings` | array | earlier episodes' endings, oldest first: `{startedAt, endedAt, reason, verdict}` per superseded ending (`startedAt` is the start of the episode the ending closes, optional on an entry recorded before the field existed), plus `termination` (task 005, #173) when that episode was told to stop, capped at the 50 most recent, `[]` in a first episode |
| `updatedAt` | string | last write of any field |
| `deadlineAt` | string | wall-clock deadline, extended by every infra wait |
| `approachStartHeads` | object | `{"<approach>": "<sha>"|null}` — the workspace HEAD `approach` started at (v0.20.1 requirement A.1, task 001), written by `_approach_start_head` the FIRST time `_step_worker` reads it for that approach and read back unchanged on every later entry for the SAME approach — another iteration of the same process, an in-process resume, or a genuinely fresh process/`LoopSupervisor` built over the same run-state tree — so the no-progress exhaustion "did this approach gain commits" comparison's own origin can never be silently reset to whatever HEAD happens to be at the moment of a restart. `null` for a non-git workspace, still recorded (distinguishing "already read" from "never read yet"). Absent for an approach whose `_step_worker` has never run |
| `preCureHeads` | object | `{"<taskId>": "<sha>"|null}` — one entry per record task `state.insert_cure_tasks`'s `invalidates` walk has re-opened (v0.23 requirement B.2, task 006, #221), keyed by the RECORD task's own id (never a verification/retake task's), carrying the workspace HEAD sha the cure pass that re-opened it started at — the same `pre_cure_head` value the caller (`LoopSupervisor._take_cure_pass`/`_take_gate_cure_pass`/`_insert_refuted_remedy_tasks`) reads once via `_workspace_head_sha()` before the call, in the exact `{"<key>": "<sha>"|null}` shape `approachStartHeads` above already uses. Written the moment the record is re-opened and emitted on that same reopen's own `task.pre_cure_head_recorded` event, so a reader can confirm the two agree without a second disk read. A LATER re-open of the SAME record id overwrites its entry with that pass's own sha — one live pre-cure baseline per record at a time, the one the CURRENT re-open owes. Read back by `state.records_pending_reconciliation` (v0.23 requirement B.4, task 008, #221), which the engine calls from BOTH completion-path writers (`LoopSupervisor._apply_reported_task_status`, the per-task verify write) every time ANY task reaches `completed`/`validated`, naming that task's own id: only a cure task some reopen actually named as its own `cureTaskId` (`task.pre_cure_head_recorded`'s own field) has anything to reconcile — every other caller is a cheap no-op. One cure PASS can insert several cure tasks whose `invalidates` name the SAME record, and all of them share the one `pre_cure_head` that pass read, so a record's live baseline can be owned by several cure tasks at once; the record is reconciled only once EVERY owner of its live baseline has itself reached `completed`/`validated`, over a single diff spanning all their commits — an owner still open (or one that ended `failed`/`skipped`) leaves the record `pending`, so no owner's clean diff can restore a record another owner then changes a cited path in. `null` when the caller's own workspace is non-git or a caller passed none, which the reconciliation hook treats as "cannot diff" and leaves the record exactly where it is. Cure-01-01 (PRD requirement B.2/B.5, DoD 2, #280): a `tasks[].sweep: true` task's entry here is never read back into a restore -- `records_pending_reconciliation` excludes any task carrying `sweep: true` before it even looks at this map, so a re-opened sweep stays `pending` regardless of what its own diff touches. Absent for a run that has never re-opened a record |
| `preCureStatuses` | object | `{"<taskId>": "<status>"}` — one entry per record task `state.insert_cure_tasks`'s `invalidates` walk has re-opened (cure-01-05, PRD requirement B.3/B.4, F05, #221), keyed by the RECORD task's own id, same key set and same overwrite-not-accumulate rule as `preCureHeads` just above, carrying the record's OWN ACTUAL status immediately before THIS reopen — `completed`, `validated`, `failed`, `skipped` or `superseded`, whichever it genuinely held, never a value derived from `cfg.vigilant`. Emitted on that same reopen's own `task.pre_cure_head_recorded` event as `priorStatus`. A record already `pending` at reopen time (a still-unreconciled earlier reopen this same approach) does NOT overwrite this entry — the true terminal status an earlier reopen already captured stays live until reconciliation consumes it. Read back by `state.records_pending_reconciliation`'s own `priorStatus` field, which `LoopSupervisor._reconcile_pre_cure_heads` restores the record to (through `state.apply_task_status_change`, `allow_un_reopen_restore=True` only for its own `source="cure-reconciliation"` call) instead of guessing `validated`/`completed` from the run's variant — the declared un-reopen edge covers all five statuses in BOTH variants for exactly that reason (`transitions.UN_REOPEN_TASK_STATUS_TARGETS`, base table only), and a candidate carrying no entry here at all is left `pending` rather than restored to a guess. Absent for a run that has never re-opened a record |
| `blockerSignatures` | object | `{"<approach>": "<signature>"}` — per-approach worker no-progress blocker signature (task 101, #61), written the moment an approach fails on the no-progress guard; `_step_replan`'s `repeated_blocker_signature` guard compares the entry for the approach that just failed against its immediate predecessor's, and a genuine match ends the run `failed` rather than spending another approach on the identical structural wall -- except on the LAST approach, which holds `exhausted` (`approaches`) instead (v0.36 requirement F.1). Absent for a run that has never stagnated |
| `blockerSignatureOrigins` | object | `{"<approach>": "<guard>"}` — the no-progress guard's name (the identifier table below spells it), per-approach origin of the matching `blockerSignatures` entry (task 012, requirement C.2, #124), written alongside it by `_record_stagnation_signature`. Task 003 (requirement C) ended plan-ingestion's own use of this shared, approach-keyed map — a zero-deliverable planning death deliberately never advances the approach counter, so the worker guard's own name is the only value ever written to this field since; the field was kept for the run history it already accumulated before task 003. Absent for a run that has never stagnated |
| `planningDeathSignature` | string or null | plan-ingestion's own two-strike signature (task 003, requirement C), NOT keyed by approach — a zero-deliverable planning death deliberately never spends a product approach, so `_step_planning` compares a failing ingestion's normalised signature against this field directly, unkeyed, to tell a genuinely repeated failure from a distinct one across consecutive planning attempts on the SAME approach. Reset to `null` the moment any ingestion succeeds. Absent for a run that has never had a plan proposal refused at ingestion |
| `planningDeathDetail` | string or null | the RAW ingestion-error text (task 007, requirement B.3, #135 wording preserved) paired with `planningDeathSignature` — quoted verbatim into the terminal reason when the two-strike guard fires on it. Absent for a run that has never had a plan proposal refused at ingestion |
| `steerRedeliveries` | object | `{"<name>": <count>}` — per-message redelivery counter (task 006, requirement B.1, #122) `_reverse_stale_steer_settlement` maintains, disk-backed and surviving a resume, the same shape `planReviewRevisions` already uses: a clean steer iteration that honestly reports `settled: false` gets the message unconsumed and redelivered while its count stays below `steer_redelivery_max`, and is instead marked settled-by-exhaustion once it reaches the cap. Absent for a run that has never had a `settled: false` steer payload |
| `verdictGatePeeks` | array | v0.17 requirement D.5 (#125 A): one `{approach, iteration, calls}` entry per `verdict_gate` iteration (either call site) whose own transcript held a tool call reading past the gate's honor-system blindness — `iterations/`, `events.jsonl`, or the per-iteration transcript file (`state.detect_verdict_gate_peek`). A recorded observation only: never consulted by `_verdict_gate_verdict`, so it never changes `verdict`. Absent for a run with `peer_verdict_gate: false` or one whose gate iterations never peeked |
| `pauseReason` | string \| null | v0.18 requirement D.1/D.2 (#142, task 036); v0.36 requirements C and F -- which engine park the run is in, written together with `state: "awaiting_input"` and `inputQuestion` (below) at the park site the moment the decision is made, and cleared back to `null` (with `state` back to `running`) when the park is answered. The engine itself never writes `state: "paused"` (that state is the operator's own `ralphctl pause`, which records `pausedBy` and no `pauseReason`), and it keeps the park's edge name here only so the step that parked re-enters the right place. Values: review's park key (v0.36 requirement B; the identifier table in the compatibility text below spells it) -- the rejection ladder's park for `review` (§4.2): a rejection whose unwaived blocking findings include one that is `curable: false`, that the reviewer escalated with `raise_operator_gate`, or that arrives with the approach's cure rounds spent, holds in `awaiting_input` before the approach is archived, ON by default (`JobConfig.operator_input_needed_pause`, disabled with `ralphctl start --no-operator-input-needed-pause`, which resolves the park at once with its unanswered outcome), so an operator can answer it (`ralphctl answer <run>`, §10.4; a ruling recorded with `ralphctl rule <run>` reaches the judges and planning but does not answer it, and a bare `ralphctl unpause <run>` is refused) before that spend happens, and the answer re-enters `review` over the SAME approach; the gate's park key (v0.27 requirement C.1, task 008; widened by cure task 002 to cover EVERY blocking-set shape; spelled in the same table) -- the peer verdict gate's own mirror of review's park, parked by the SAME ladder (§4.2): a `verdict_gate` rejection holds in `awaiting_input` when a blocking finding is `curable: false` or the current approach's cure-round allowance (`cure_pass_ceiling` plus that approach's `cureRoundTopUps` entry, one count shared with review) is already spent (`LoopSupervisor._cure_pass_ceiling_spent`), whether its blocking findings are all-curable (`gateRejectionEnding: "rejected_cure_unavailable"`), mixed, or all-incurable (`gateRejectionEnding: "rejected_on_the_merits"` -- a label only: the rejection is parked, never failed on the spot) -- ON by default through the SAME `JobConfig.operator_input_needed_pause` flag; the answer re-enters `verdict_gate` (never `review`, which has already spoken `verified` for this approach) over the SAME approach, and like review's park it is left by `ralphctl answer <run>` or ended by `ralphctl abort <run>` (the abort sets `aborted` with no answer and no further dispatch); and `"commit_secret"` (task 030, requirement I.3, #210; v0.36 C.5, §4.6) -- the task-boundary commit-secret-scan park, recorded from `worker` with a `secret` `inputQuestion` and no review verdict behind it; it emits no `operator_escalation` event (its record is the `commit_secret_scan` event), never expires, and is left by `ralphctl answer <run> --secret-handled` once the commit scan of the offending range is clean (or ended by `ralphctl abort <run>`, which needs no answer), continuing at `worker`; a ruling never releases it (v0.36 D.1: a `ralphctl rule` ruling releases no park, and the one ruling that releases a park by itself, an applied `amend <task> --reopen --file <ruling>` of a task the park names, releases only a `petition_hold` or dead-end park, never this one); and `"petition_hold"` (v0.38 A.5) -- recorded from `worker` with a `petition_hold` `inputQuestion` when every actionable task waits only on unsettled `petitioned` tasks and the prompt adjudication episode did not settle them; it emits no `operator_escalation` event, never expires, and is left by `ralphctl answer <run>` after an `amend --waive <task>`, `amend <task> --status validated|skipped` or `amend <task> --reopen --file <ruling>` ruling, continuing at `worker`, which re-reads the plan; the `--waive` and `--status` rulings leave the park held until that bare `answer`, but a `--reopen` whose task the park's `heldTasks` names releases the park by itself, with no separate answer (a reopen of a task the park does not name leaves it held), and `ralphctl abort <run>` ends the run from it; and `"verified_unchanged"` (v0.38 B.2, B.3) -- recorded from `review` (`inputQuestion.judge: review`) with a `verified_unchanged` `inputQuestion` when the final review would be dispatched on the review state key a deferred VERIFIED already judged, or from `verdict_gate` (`inputQuestion.judge: verdict_gate`) when the final peer verdict gate would be dispatched on the key its own earlier usable verdict judged; it emits no `operator_escalation` event, never expires, and is left by `ralphctl answer <run>` after a change (an `amend` ruling, a commit), continuing at the judge's own step -- `review` for a `review` park, `verdict_gate` for a `verdict_gate` park -- which first checks for a blocked task (a plan the change left holding one is the `unreachable` dead end, never judged; §4.6) and then compares the key again, parking again without a dispatch when nothing changed. and the dead-end park (v0.41 A, §4.6; `pauseReason: "operator_input_needed"`, the findings park's key, shared with it, so the two are told apart by `inputQuestion.kind: "dead_end"`, which names the dead-end kind and the stuck `tasks`) -- recorded from `worker` when a dead end is detected under `dead_end: pause` or the resolver escalates; it never expires, and it is left by `ralphctl answer <run>` with no options after the operator repaired the plan, by an applied `amend <task> --reopen --file <ruling>` of a task its `tasks` names (the park is released with no separate answer, and a reopen of a task it does not name leaves it held), or ended by `ralphctl abort <run>`; and `"phase_gate_operator_input_needed"` (v0.37 D.3) -- a plan phase's park, recorded from `worker` when the phase review or the phase peer gate rejects a plan phase by the same ladder (an incurable blocking finding, a raised operator gate, or the approach's cure rounds spent), with `planPhase` on `inputQuestion` and on its `operator_escalation` event; it is left by `ralphctl answer <run>`, continuing at `worker` (`paused_resumed_phase_gate`) or `replan`, or ended by `ralphctl abort <run>`. While a run is parked in any of these, `approach` and `phase` are left untouched and the approach is not archived; `ralphctl abort <run>` (`POST /abort`) from any park is the ordinary terminal write instead: `state: "aborted"`, `phase: null`, `pauseReason` and `inputQuestion` back to `null`, `approach` kept, no answer and no further dispatch. No other value exists: every other stop the engine used to take as a pause is an infra fault under the outage budget, ends `failed` with an `ending`, or heals itself to the next approach (§4.2, §8.4), and a 0.35 run directory that recorded a `pauseReason` loads as `awaiting_input` (the compatibility text below). Absent/`null` for a running run and for an operator `POST /pause` |
| `pausedBy` | string \| null | v0.36 requirement A.3 -- who holds a `paused` run: always `"operator"`, written with `state: "paused"` by `LoopSupervisor.pause` the moment the pause is taken (before the loop waits on it) and cleared to `null` by `unpause`. `null` on every other state. Not a hat-contract field |
| `pauseNote` | string \| null | v0.36 requirement A.3 -- the operator's note given to `ralphctl pause --note` / `POST /pause {"note"}`, written beside `pausedBy`; `null` when none was given or the run is not `paused` |
| `pauseDetail` | object \| null | always `null` on a v0.36 engine: the provider refusal, the judge no-verdict and the rate-limit ceiling it used to describe no longer stop the run on a pause (v0.36 requirement F; a refusal and the ceiling end `failed` with an `ending`, a judge no-verdict retries under the outage budget, §8.4). A 0.35 run directory can still carry an object here, which `ralphctl status` still renders as its `paused:` line |
| `inputQuestion` | object \| null | present while `state` is `awaiting_input` (v0.36 requirement C.1), `null` otherwise; written in the same status write as `state`, before the engine waits, and cleared by `resume()`. `kind` (`"findings"` \| `"secret"` \| `"petition_hold"` \| `"verified_unchanged"` \| `"dead_end"`; the four non-findings kinds have `trigger` equal to `"commit_secret"`, `"petition_hold"`, `"verified_unchanged"` and `"dead_end"`, an empty `findings`, `expiresAt` `null` and `onTimeout` `"never"`; the secret park carries `judge: null` and the hit's `sha`, `part`, `variable`, `baseSha` and `headSha`; the petition hold carries `judge: null`, `heldTasks` -- each held task with its petition and dependents -- and the question `text`; the unchanged-review park carries `judge` `"review"` or `"verdict_gate"` (the judge that would have been dispatched), `heldTasks` -- each non-terminal task with what blocks it --, `reviewStateKey` (the unchanged key, the `reviewStateKeys` shape) and `text`), `trigger` (on a findings park `"incurable"` \| `"reviewer_escalation"` \| `"cure_rounds_spent"` \| `"last_cure_pass"`, the last one only with `confirm_last_cure_pass`, v0.43 A.8), `judge` (`"review"` \| `"verdict_gate"` \| `null`), `findings` (one `{id, clause, severity, curable, text}` per blocking finding, `id` = `F<n>` in the judge's finding order, `text` = the finding's evidence), `cureRoundsUsed` / `cureRoundsAllowed` (this approach's cure passes taken -- review's plus the gate's -- and `cure_pass_ceiling`), `approach` / `maxApproaches`, `parkedAt`, `expiresAt` (park time plus the input timeout, 60 minutes by default; `null` when the timeout is `0` and on every non-findings kind), `onTimeout` (`"cure_now"` \| `"next_approach"` \| `"exhausted_approaches"`, what the engine does when `expiresAt` passes unanswered, or `"never"` on a non-findings kind) and, only on a park a plan phase's gate raised (PRD v0.37 requirement D.3, §4.2), `planPhase` (the phase's id; `judge` then names the phase review or the phase peer gate, and the answer is carried out inside that phase). A park from the final review or the final peer gate has no `planPhase` key |
| `deadEnd` | object | v0.41 A -- present only while a detected dead end is being handled or is parked: `{kind, tasks, approach, state}` with `kind` one of `unreachable`, `no_selectable`, `stagnation`, `validation_exhausted` and `state` `resolving` \| `escalated`; absent when there is none (§4.6) |
| `planPhase` | object \| null | PRD v0.37 requirement F.2/F.3 (#313): the active plan phase, `{id, title, index, count, gate}` -- `id`/`title` of the earliest `phases[]` entry whose gate is not `passed` (the last phase once every earlier gate has passed), `index` its 1-based position of `count` phases, `gate` its gate state (`closed`, `reviewing` or `passed`, §4.2) -- and `null` while the plan has no `phases`. Every `status.json` the engine publishes carries the key: `RunDir.update_status`, the one writer of the file, derives it from the persisted plan on each write, so it is present as an explicit `null` from the first write of initial planning (no `tasks.json` yet) and on a resumed run dir with no phases, never merely missing, and `RunDir.write_tasks` republishes it on every plan write (the new plan, every gate move), so it never disagrees with `tasks.json`; `GET /status` and `ralphctl status --json` carry the same object, and `ralphctl status` prints it as `plan:      phase <index>/<count> <title> · gate <state>` on a phased plan only. The `phase_gate.due`, `phase_gate.passed` and `phase_gate.rejected` events (§5.4) each carry `planPhase`, `approach` and `round`, and `phase_gate.rejected` also the blocking-finding count |
| `inputAnswer` | object \| null | the answer `LoopSupervisor.answer` accepted (v0.36 requirement C.3) -- `outcome`, `judge`, `approach`, `waived`, `accepted`, `cureRounds`, `approachesGranted` -- written before the park is released and cleared by `_step_paused` as it carries the outcome out; `null` otherwise |
| `reviewStateKeys` | object | v0.38 B.1 -- `{"<approach>": {"dispatched": key, "verifiedDeferred": {"key": key, "verdict": "VERIFIED", "blockers": [...]}}}`; a `key` is `{"head": "<workspace HEAD sha>", "tasks": [["<task id>", "<status>", <settled>], ...]}` sorted by task id. `dispatched` is written before every final-review attempt, retries included (and drops the earlier `verifiedDeferred`, never `gateJudged`); `gateJudged` (`{"key": key}`) is written when the final peer verdict gate returns a usable verdict (v0.38 B.3), and a gate entry on an equal key parks `verified_unchanged` with `judge: verdict_gate` instead of dispatching, whatever the budget now allows (an earlier record's `cureRoundsAllowed` is ignored); `verifiedDeferred` is written when a VERIFIED verdict defers to the worker and carries that dispatch's own `dispatched` key. A dispatch on a key equal to `verifiedDeferred.key` is not made: it always parks `verified_unchanged`, whatever blockers remain. Absent until the first dispatch |
| `rejectionSignatures` | object | `{"<approach>": "<signature>"}` -- per-approach findings-channel REJECTION signature: the sorted, normalised blocking-clause set (`LoopSupervisor._review_rejection_signature`) of a review rejection, written the moment the rejection ladder (§4.2) parks it or resolves it as an unanswered park. An operator ruling filed against the park resolves its own `signature` from this entry (`RunDir.add_ruling`). It is bookkeeping for that reader only: the ladder never compares it with an earlier approach's, so a repeated signature parks or cures like any other rejection. Disk-backed and survives a resume. Absent for a run that has never recorded a review rejection |
| `curePasses` | object | `{"<approach>": <count>}` — v0.18 requirement C.1/C.2 (#141) per-approach cure-pass counter: a `rejected` review whose blocking findings are all `curable: true` and which is an ACTUAL first review of that approach (no `kind: "granted"` `cure-lineage.json` entry names it, so `LoopSupervisor._is_confirmation_review` is false; a REFUTED-remedy insertion's own `kind: "remedy"` entry alone never makes it a confirmation review) takes the `review -> worker` cure-pass edge (cure tasks appended, `origin: "review-cure"`) instead of replanning, as long as the approach's own cure rounds are not spent. This counter's entry reading `0` is NOT on its own a first review: a pass the peer verdict gate grants increments `gateCurePasses`, never this counter, so a confirmation review that follows a gate-only pass still reads `0` here and is nonetheless a confirmation review (`_review_rejection_curable_ignoring_ceiling` checks `_is_confirmation_review` BEFORE it consults this counter); one that reopens every root that gate pass targeted is a no-progress rejection, which spends one more round and cures while the approach has rounds left. Cure rounds are counted per approach (v0.36 requirement C.2): this counter plus `gateCurePasses`' entry for the same approach (`LoopSupervisor._cure_rounds_used`) must be below that approach's allowance (`_cure_rounds_allowed`: `JobConfig.cure_pass_ceiling`, job.yaml key `cure_pass_ceiling`, default 3, plus the approach's `cureRoundTopUps` entry), so a freshly replanned approach starts at zero. A same-set or superset (no-progress) rejection with rounds left spends one round and cures; it never archives directly. The run-wide total of this counter and `gateCurePasses` (`_cure_passes_for_run`) stays readable for display and gates nothing. Disk-backed and survives a resume. Absent for a run that has never taken a cure pass |
| `cureBlocking` | object | `{"<approach>": [<clause>, ...]}` — v0.20 requirement E.1 (#167, task 030) companion to `curePasses`: the blocking clause set (`findings.blocking_finding_clauses`, sorted) the MOST RECENT granted cure pass for that approach recorded, written by `LoopSupervisor._take_cure_pass` in the same status update that increments `curePasses[approach]`. `_cure_pass_blocking_clauses` reads it back for an ORDINARY (non-confirmation) review's `blockingBefore` bookkeeping; a confirmation review's targeted roots come from `cure-lineage.json` instead (v0.27 requirement B.4, #274, task 007, `_cure_pass_targeted_roots`), never this field. Neither comparison refuses a cure (v0.36 requirement C.2): a later rejection in the same approach that repeats or is a superset of this set spends one round and cures like any other while the approach has rounds left. Still written unconditionally by every granted pass, confirmation review or not, so a later approach that never takes another confirmation review still has it available. Disk-backed and survives a resume; absent for a run that has never taken a cure pass |
| `cure-lineage.json` (own file, not a `status.json` key) | object | v0.27 requirement B.5 foundation (#274): `{"passes": [{"approach", "kind", "preCureHead", "findings", "recordedAt"}, ...]}` -- one entry per CALL that `state.insert_cure_tasks` makes which inserts at least one cure task (with one exception, PRD v0.43 A.6: a `pass_kind="remedy"` call whose cure tasks sit in more than one plan phase -- remedies of petitioned tasks in different phases, answered in one review verdict -- appends one `kind: "remedy"` entry per donor phase instead, in first-seen order, each carrying that phase's `planPhase` and only the findings of the cure tasks placed in it), appended (never overwritten or replaced) by `state.insert_cure_tasks` itself, covering all THREE of its callers through this one write path: `LoopSupervisor._take_cure_pass` (review's own granted-cure-pass edge), `_take_gate_cure_pass` (the peer verdict gate's granted-cure-pass edge), and `_insert_refuted_remedy_tasks` (a REFUTED-petition remedy insertion, which spends neither `curePasses` nor `gateCurePasses`) -- so a REFUTED-remedy insertion appends a lineage entry through the same write path a granted cure pass does. `kind` (cure-01-01/VG-01) tells the two apart: `"granted"` from the first two callers (`insert_cure_tasks`'s own `pass_kind` default), `"remedy"` from the third; an entry with no `kind` reads as `"granted"`. `LoopSupervisor._is_confirmation_review` reads true only once a `kind: "granted"` entry names the approach -- a lineage holding only remedy entries for it is never a confirmation review (PRD B.1's "at least one cure pass"). `findings` is `{"<cureTaskId>": {"clause", "curedWhen"}}`, one entry per blocking finding THIS call inserted a cure task for, keyed by that cure task's own (collision-resolved) id -- the finding's RAW `clause`/`cured_when`, read before `_repair_cure_task_criteria` may fold an overrun `cured_when` into something shorter. `preCureHead` is the same `pre_cure_head` value the caller handed to `insert_cure_tasks` (`_workspace_head_sha()`, `null` for a non-git workspace or a caller with none to give). `preCureRepoHeads` (PRD v0.42 A.3, optional, additive) is `{"<checkout path relative to the workspace>": <sha or null>}` -- one entry per git checkout directly under a workspace whose root is not itself a checkout (`LoopSupervisor._workspace_repo_heads`, `null` for a checkout whose head does not resolve); absent for a single-checkout workspace (its `preCureHead` already says it) and in every run dir 0.41 wrote, which still reads unchanged. Status's `preCureHeads` reconciliation is unaffected. `state.read_cure_lineage`/`cure_lineage_path` are the one reader/path -- re-read from disk on every call, never cached, so a fresh `LoopSupervisor` over the same run dir (a resume, or a second process/test) sees byte-for-byte the same record a live one wrote. At the run root, like `approach-metadata.json` beside it -- one file answers for every approach and every pass the run ever takes, never archived per-approach by `_archive_approach`. The review prompt's own "## Confirmation review" section (B.1, task 005, `LoopSupervisor._confirmation_review_context`) reads this record to list the MOST RECENT GRANTED entry's (`kind: "granted"`, selected by `LoopSupervisor._latest_granted_cure_pass`) own findings and diff range (starting at that entry's own `preCureHead`) for the approach under review -- a `kind: "remedy"` entry appended after it never replaces or narrows the listed ids or moves the range's start; the identity-based targeted-root set (B.4, task 007, `LoopSupervisor._cure_pass_targeted_roots`; recorded, never a refusal since v0.36 requirement C.2) reads the same MOST RECENT GRANTED entry's own `findings` keys and follows each one's `tasks[].reopensCureTaskId` back through it to a finding's root cure task, to build the previous pass's own targeted-root set a confirmation review's rejection is compared against. Absent for a run whose `insert_cure_tasks` has never inserted a cure task at all, on any of its three callers. |
| `gateCurePasses` | object | `{"<approach>": <count>}` — v0.21 requirement A.1 (#192, task 001) per-approach cure-pass counter for the PEER VERDICT GATE's own rejection, kept under a separate key from `curePasses` so a cure pass the gate takes is never conflated with one review already took on the same approach: a `rejected` `verdict_gate` verdict whose blocking findings (`RunDir.verdict_gate_findings_json_file`) are all `curable: true`, carry no criteria-tamper finding, and which arrives while the approach's cure-round count (this counter's entry plus `curePasses`' own for the same approach — `LoopSupervisor._cure_rounds_used`; v0.36 requirement C.2) is below that approach's allowance (`JobConfig.cure_pass_ceiling`, job.yaml key `cure_pass_ceiling`, default 3, plus the approach's `cureRoundTopUps` entry), so both cure channels spend from one per-approach count takes the `verdict_gate -> cure` edge (cure tasks appended via the same `state.insert_cure_tasks` review's own cure pass uses, `origin: "review-cure"`) instead of archiving the approach and replanning (or ending the run on the last approach). Disk-backed and survives a resume. Absent for a run that has never taken a gate cure pass |
| `cureRoundTopUps` | object | `{"<approach>": <N>}` — v0.36 requirement C.2: the cure rounds an operator added to ONE approach's allowance through `PATCH /config/budget`'s `curePassCeiling` knob (`ralphctl budget <run-id> --cure-passes +N\|N`), written by `LoopSupervisor.set_cure_pass_ceiling` for the approach that is current when the knob is applied. Never carried to a later approach, which starts at `cure_pass_ceiling`. Disk-backed, so it survives a resume with no startup seeding. Absent for a run that has never been topped up |
| `finalReviewPetitions` | object | `{"approach": <n>, "obligations": [...]}` -- PRD v0.42 B.1 (additive): the obligation of every petition approach `n`'s final review was put, recorded by `LoopSupervisor._review_outstanding_petition_obligations` the first time the plan reads as finished but for those petitioned tasks. Each stays outstanding for every later pass of that approach's final review (a retry after a fault, a pass after a restart, an answer to its park) while its task is an unsettled `petitioned` task. Entries for another approach are ignored. Absent for a run never in that shape, and on a 0.41 run dir |
| `gateRejectionEnding` | string | v0.21 requirement A.4 (#192, task 004) — which of FOUR endings the peer verdict gate's MOST RECENT outcome was. The fourth, `"no_verdict_output_truncated"`, is not a rejection: the gate (or, with the same value, the review hat) produced no verdict after every `judge_retry_max` retry, so the hat is asked again after an infra backoff under the outage budget (v0.36 F.3) or, with that budget spent or no budget left, the run ends `unreviewed`; each re-dispatch after a backoff clears the field, and `ralphctl status` words it `gate: no verdict (output truncated)`. The other three are rejections:  `"rejected_on_the_merits"` (no curable path existed — the gate's own mirror of A.3's mixed/incurable case), `"rejected_cure_taken"` (this rejection took the `gateCurePasses` cure-pass edge above), or `"rejected_cure_unavailable"` (every blocking finding WAS curable but the approach's cure-round allowance was already spent — A.2's budget-exhausted case). v0.36 requirement B: both `"rejected_cure_unavailable"` and `"rejected_on_the_merits"` take the peer gate's `awaiting_input` park (the rejection ladder, §4.2) whenever `JobConfig.operator_input_needed_pause` is on (the default), unarchived and unreplanned exactly like `"rejected_cure_taken"` above; `"rejected_on_the_merits"` is only the label of a rejection with an incurable blocking finding -- the run is never ended `failed` on it. With the park disabled the rejection resolves at once as an unanswered park: archive and replan while an approach is left, else the `exhausted` (`approaches`) hold. The no-verdict value is written by `LoopSupervisor._park_judge_no_verdict` (one writer for both hats) before the outage-budget retry or the `unreviewed` tail. The three rejection values are written by `LoopSupervisor._step_verdict_gate` (`_gate_rejection_ending`) on every gate rejection, before the cure/replan/tail edge that rejection takes, so it survives into whichever terminal record eventually results; `ralphctl status` renders each value with its own distinct wording (`cli.main._format_gate_rejection_ending_lines`) instead of leaving the three rejections to read as the same `state: failed` / `verdict: unverified`, and the no-verdict value as anything but a gate that never spoke. A `last_cure_pass` park (v0.43 A.8, `confirm_last_cure_pass`) at the final peer gate clears the field: one round is still left and no edge is taken yet, so it is neither `"rejected_cure_taken"` nor `"rejected_cure_unavailable"`; the answer or the input timeout that starts that round writes `"rejected_cure_taken"` as it takes the `gateCurePasses` edge, an allowance cut to zero while parked writes `"rejected_cure_unavailable"` when the spent-rounds park replaces the question, and any other answer (a waiver, a replan) leaves it absent. Disk-backed and survives a resume, overwritten by each later gate outcome that writes it. Absent for a run whose peer verdict gate has never rejected and never ended without a verdict; a run with no rejection at all still carries `"no_verdict_output_truncated"` the moment its gate exhausts its retries with no verdict, and loses it again when an unpause re-dispatches the gate |
| `taskAbsorptionStreak` | object | RETIRED at task 004 (v0.20.1 PRD requirement B.1, gate finding VG-002) -- nothing writes this key any more. Formerly (v0.19 requirement B.2, #153, task 011) the vigilant hand-off counter, `{"taskId": <id>, "count": <n>}`: consecutive worker iterations spent on the SAME task, each landing a real commit (git-HEAD witness) but no completion signal, since the last one that did not. At `count == task_absorption_max_iterations` (default `3`) the engine used to write `awaiting-validation` on the worker's own behalf, appending a `notes` entry on the task naming the hand-off, and route to `verify` exactly like an ordinary completion, REGARDLESS of whether any progress claim on the task was ever corroborated -- `LoopSupervisor._record_task_absorption_streak` and its call site are deleted outright, not merely widened, because the pre-existing progress-budget/forced-split path (task 016, `progressBudget` below) already governs exhaustion independently. Always absent now |

Cost fields deserve their own contract, because **a missing price is not a
price of zero**:

| field | where | meaning |
|---|---|---|
| `costUSD` | iteration usage and every bucket | money the provider actually quoted |
| `costPriced` | iteration usage | `false` when tokens were billed that the provider quoted no usable price for |
| `costZeroQuoted` | iteration usage | `true` when the provider quoted exactly `0` for non-zero billable tokens — an *implausible zero*, recorded as unknown rather than as free (§8.6) |
| `costFree` | iteration usage and buckets | `true` only when a route the operator **declared** free priced this traffic, which is the one way a `$0.00` over billable tokens is believed |
| `costBasis` | iteration usage and buckets | `subscription` for a `claude-code` iteration on the subscription route (billed against the plan, `costUSD` is exactly `0.0`); `metered` for a `claude-code` iteration on a model the profile's `anthropic_compatible` block maps (E.6, `ClaudeCodeRunner._account_cost`), whose `costUSD` is the operator's `pricing:` rate for the ralphd ref (`costPriced: true`), else unpriced (unknown cost), and which never carries the SDK's `total_cost_usd` in `costUSD`, `costDerivedUSD` or `listEquivalentUSD`; on a bucket, `subscription` while every contributor was subscription and `mixed` once anything else billed (§8.6) |
| `listEquivalentUSD` | iteration usage, buckets and `cost_breakdown` | the SDK's list price for subscription traffic (never for a mapped `anthropic_compatible` `claude-code` call, E.6), summed per bucket and **never** added to `costUSD` (§8.6); readers add `listEquivalentDisplay` |
| `payer` / `basis` | iteration usage (and router/contract usage) | who pays for this call and how (#298): stamped by the engine from job.yaml's `billing` at call time (`JobConfig.billing_for`, `state.stamp_billing`), so a later profile edit never rewrites history. `basis` is one of `metered`, `subscription`, `chargeback`, `free`; it never replaces `costBasis`. Absent for a run with no `billing` (every run started before 0.32.1, and `--llm none`) |
| `listEquivalentQuotedUSD` / `listEquivalentDerivedUSD` | iteration usage and buckets | a `pi` route stamped `subscription`/`free` (#298): the provider-quoted `costUSD` and the derived `costDerivedUSD` the runner recorded, RELOCATED here (their sum is added to `listEquivalentUSD`) while `costUSD` becomes `0.0` with `costFree: true` (and `costBasis: "subscription"` for a subscription). Money only moves between keys; the rates are never changed |
| `listEquivalentPriced` / `listEquivalentDerived` / `listEquivalentZeroQuoted` | iteration usage only | the same stamp renames `costPriced`/`costDerived`/`costZeroQuoted`, values kept, so iteration usage stays an information superset of the unstamped record |
| `listEquivalentUnpricedTokens` | iteration usage and buckets | tokens of zero-priced (`subscription`/`free`) usage that nothing could list-price -- the whole iteration's token total when any part of its list price is missing, so an upper bound. Present only when `> 0`. It makes `format_cost` say `$0.0000 (list-equivalent unavailable)` instead of a silent `$0`, and a bucket's list-equivalent read `$X+ (partial, rest unavailable)` -- the expected reading for a `claude-code` iteration that timed out or was interrupted before the SDK reported its list price |
| `byPayer` / `byModel` | status.json `usage` | `byPayer` maps each payer label to a bucket of the same counters and cost fields as any other, plus its merged `basis` (`mixed` once one label saw two bases) and `byModel`, one bucket per REQUESTED model ref (`(default model)` when none). For every numeric field the sum over `byPayer` equals the total, as for `byPhase`. Absent for a run never stamped (§8.6) |
| `costDerivedUSD` / `costDerived` | iteration usage and buckets | money computed from a rate table (operator map or built-in), kept in its own field so it can never be summed with a quoted price |
| `costStatus` | buckets only | absent (fully priced) \| `partial` (`costUSD` is a lower bound) \| `unknown` (no price at all) \| `derived` |
| `costDisplay` | added by readers | the rendered string from `state.format_cost()` — e.g. `unavailable`, `$0.56+ (partial, rest unavailable)`, `~$0.45 derived` |

`costDisplay` is not stored: the hub's server attaches it next to the raw numbers
so every surface words an unknown cost identically. `autoResume` is likewise not
engine-written — the host merges `{attempts, lastAt, maxAttempts}` (plus
`iterationsUsed`, `gaveUp`, `reason`) from `auto-resume.json` into the status
payload it serves, and the `tasks` counts and `steering: {pending, consumed}`
summary are synthesized from `tasks.json` and `steering/` on read — the counts
through the hardened reader of §5.3, which also attaches its
`tasksStale`/`tasksSource` contract beside them.

`deadEndSetting` (v0.41 A) is host-merged by `ralphctl status` the same way:
`{value, source}` read from the run's `job.yaml` (`dead_end`, `dead_end_source`),
present only once something set it (`source` is not `default`; a 0.40 run directory
records neither and reads `resolve` / `default`, so its output is the one 0.40 printed),
shown as the `dead end:` line beside the `deadEnd` object of a dead end in progress (§4.6).

`llmHeaders` (v0.20 requirement J, #177, task 047) is host-merged the same
way: a plain `name -> value` map read from `<config-dir>/llm-wiring.json`
(never from `status.json`), attached by `ralphctl status`/the hub/`ui_server.
_with_llm_headers` through the ONE shared reader (`llm_profiles.
read_llm_wiring_headers`) so a header's redaction cannot read differently on
one surface than another. Every value that came from a
`${env:}`/`${file:}`/`${cmd:}` reference is already replaced with
`llm_profiles.MASK`; a literal header value (a plain ticket id) stays
visible. A wiring file written before task 047 carries no `headerRefNames`
key at all (its `${env:}` headers were already resolved into `headers` with
nothing recording that they had been references), so every value of such a
file is masked wholesale rather than guessed literal — the names still
show. Empty for a run with no `--llm-header` wiring at all.

`liveSiblings` (v0.38 E.2, #319) is host-merged the same way: the number of running `ralphd.run=<run>` containers when the run is not running (terminal or `exhausted`), else `null` (running, or docker could not answer).

`dockerAccess` (#297, v0.32.2) is host-merged the same way, by `ralphctl
status` and the hub (`ui_server._with_docker_access`, which also adds the
rendered `dockerAccessLine`): `{enabled, setBy, at}` read from
`<config-dir>/docker-access.json` (never `host.json`, which lives in the
agent-writable run dir) through `state.read_docker_access`, with `enabled`
`null` for a run that predates the record, plus `unreadable: true` when the
record exists but cannot be read; the CLI adds `line`, rendered by the
shared `state.format_docker_access`. Always present, and never taken from a
proxied engine payload.

`runSecretsMount` (v0.19 requirement E.4, #150/#152, task 020) is host-merged
the same way: `ralphctl start`/`resume` bind a mode-0700 host directory,
`run_secrets_dir(run_id)` (`<config>/<run>/run-secrets/`), at the fixed
container path `petitions.DEFAULT_RUN_SECRETS_DIR`
(`/var/lib/ralphd/run-secrets`), so a per-run petition-adjudication MAC key an
earlier episode minted (§4.3's mid-run adjudication) survives a `resume`'s
fresh container. `ralphctl status`/`doctor` add `{path, target, bound,
keyAvailable, keyFiles, fallbackCheck}`: `bound` is whether the mount was
created at all, `keyAvailable`/`keyFiles` (`run_secrets_key_files`) is the
strictly weaker fact that a non-empty key file actually survived into it, and
`fallbackCheck` — the `events.jsonl` `petition_adjudications_recorded` MAC
witness — is named whenever no key is available (a bound-but-empty mount, the
ordinary single-uid shape, reads identically to one never bound at all).

`model` is the model *observed* in an iteration's own `message_end`, not the
reference the engine requested: the requested one is `null` exactly when the
agent picks its own model, which is the case a reader most needs an answer for.
It is written only when an iteration observes one, so a zero-traffic attempt
cannot erase a known id, and the per-iteration ids stay in `meta.json` (§5.5)
while `status.json` answers "which model is this run using".

```json
{
  "runId": "v05-smoke", "state": "succeeded", "schemaVersion": 1,
  "health": "ok", "infraWait": null, "infraWaitTotalS": 0.0,
  "createdAt": "2026-08-19T16:43:46Z", "startedAt": "2026-08-19T16:43:46Z",
  "deadlineAt": "2026-08-19T17:03:46Z", "endedAt": "2026-08-19T16:45:24Z",
  "updatedAt": "2026-08-19T16:45:24Z",
  "iterationsBudget": 8, "maxApproaches": 2, "onComplete": "exit",
  "verdict": "verified", "approach": 1, "phase": null,
  "iteration": 5, "iterationsUsed": 5, "currentIteration": null,
  "usage": {
    "input": 54, "output": 6027, "cacheRead": 136143,
    "cacheWrite": 20434, "totalTokens": 162658, "costUSD": 0,
    "byPhase": {
      "planning": {"totalTokens": 19204, "costUSD": 0},
      "worker":   {"totalTokens": 124960, "costUSD": 0},
      "review":   {"totalTokens": 18494, "costUSD": 0}
    },
    "byApproach": {"1": {"totalTokens": 162658, "costUSD": 0}}
  },
  "unconsumedSteering": []
}
```

A run sitting out a gateway outage keeps `state: "running"` — adding a
`degraded` state value would break every consumer's terminal-state logic —
and carries the condition in the two dedicated fields instead:

```json
{
  "state": "running", "health": "degraded", "infraWaitTotalS": 7.0,
  "infraWait": {
    "since": "2026-08-19T18:02:11Z", "attempt": 3, "phase": "worker",
    "error": "no LLM traffic within startup window",
    "nextAttemptAt": "2026-08-19T18:02:26Z",
    "waitedS": 7.0, "budgetS": 14400.0, "remainingS": 14393.0
  },
  "currentIteration": {"phase": "worker",
                       "note": "retrying after infra fault (attempt 3, next in 15s): ..."}
}
```

**Ending fields are episode-scoped.** An *episode* is one engine process over one
run dir — a fresh start or a resume. `endedAt`, `reason` and `verdict` say how an
episode *ended*, so the write that enters `running` re-bases all three (as it
already does `health` and `infraWait`) instead of leaving the previous engine's
values to be read as this one's. Without it (#30) `selfdev-v06-release` finished
`succeeded / verified` while `ralphctl status` still printed `reason: signal 15`
from a `pkill` two episodes earlier, and a *running* resumed run showed an
`ended` timestamp **before** its `started` one, because `startedAt` is rewritten
every episode and `endedAt` was not. Because the reset happens once per episode,
a terminal run's `endedAt`/`reason` remain exactly what its final episode wrote.

The superseded ending is kept, not dropped: `previousEndings` appends
`{endedAt, reason, verdict}` (oldest first, capped at the 50 most recent — the
document is rewritten in full on every status update). The terminal `state` event
in `events.jsonl` records *which* state an earlier episode reached but neither
its reason nor its verdict, so discarding the field would lose the only record of
why a run was killed two episodes ago. A crashed episode appends nothing (it left
no ending), so no ending can be recorded twice. Task 005 (#173): `termination`
was ONCE deliberately left unreset here on the theory that clearing it would
erase the only status-side trace of an operator's intent — but that made a
terminal run's `status.json` lie instead: a run stopped by `docker stop` two
episodes ago, resumed and then edited into a clean success, still read
`termination: {class: "operator", ...}` at the top level, which any consumer
of `termination` reasonably reads as "this run was aborted". The trace is not
lost, only relocated: the SAME write that appends the superseded ending also
folds that episode's `termination` (if any) into it, and archives the on-disk
`operator-termination.json` marker into `previous-endings/NN-operator-
termination.json` (§5.1) — the top-level key is then REMOVED for the fresh
episode (`state.REMOVE_STATUS_KEY`, the `update_status` sentinel that deletes a
key rather than nulling it), exactly like `endedAt`/`reason` are reset, so it
describes the CURRENT episode only. Removal rather than `termination: null`
matters because a presence test is how a `--json` consumer, the hub or a
classifier asks "was this run told to stop?": a run stopped by an operator two
episodes ago and then resumed into `succeeded / verified` carries no
`termination` key at all.

#### Loading a 0.35 run directory (compatibility)

This is a load-time mapping for run directories 0.35 wrote, not behaviour of
the current engine: v0.36 never writes `timed_out`, and never writes `paused`
for a stop of its own. `ralphd-engine` applies it once at startup
(`RunDir.migrate_legacy_stop_state`, built on `state.legacy_stop_patch`),
before its first status write of the episode, and the write keeps the
migrated `awaiting_input` or `exhausted` state. Committed fixture run
directories under `tests/fixtures/compat_035/` and
`tests/component/engine/test_compat_035_run_dirs.py` pin each case.

| a 0.35 `status.json` carrying | loads on 0.36 as |
|---|---|
| `state: "timed_out"` | `exhausted`, `exhaustedBudget` read from the recorded `reason` (a note naming the iteration budget is `iterations`, anything else `time`); the `reason` is kept |
| `state: "paused"` with a `pauseReason` (0.35 stamped one on every stop the engine took itself, naming each reason PRD A.1 retired, and on no operator pause; v0.36 stamps `pausedBy: "operator"` instead) | `awaiting_input` with an `inputQuestion` of `kind: "findings"`, `trigger: "cure_rounds_spent"`, `judge` `verdict_gate` for the peer gate's reason and `review` otherwise, and `expiresAt` equal to the load time plus `input_timeout_min` (`null` for `0`); `pauseReason` is kept for the resume routing. A second load finds `awaiting_input` and keeps the first load's `expiresAt` |
| run-wide `curePasses` / `gateCurePasses` objects | kept as they are for display (`LoopSupervisor._cure_passes_for_run` sums them); the current approach's rounds, in the question and in every allowance check, are read from that approach's own entry (`_cure_rounds_used`) |

A `paused` run with no `pauseReason`, or stamped `pausedBy: "operator"`, is the
operator's own pause and loads unchanged.

**The identifier table: tokens 0.35 used as pause reasons that 0.36 still
writes as other identifiers.** Several names PRD A.1 retired as pause reasons
survive in 0.36 data under a different meaning. None of them is a reason a run
stops on, and this table is the only place the stop-state sections spell
them, so a reader holding a 0.35-era name can tell which is which. Everywhere
else they are called by the role in the right-hand column.

| token | what it is on 0.36 |
|---|---|
| `operator_input_needed` | review's park key: the `pauseReason` an `awaiting_input` findings park from `review` records (with `inputQuestion`) so the answer re-enters `review` (which first checks for a blocked task: an unreachable plan is a dead end, never reviewed), and the `reason` of that park's `operator_escalation` event |
| `verdict_gate_operator_input_needed` | the gate's park key: the same, for a park from the peer verdict gate; the answer re-enters `verdict_gate` (which first checks for a blocked task: an unreachable plan is a dead end, never judged) |
| `phase_gate_operator_input_needed` | a plan phase's park key (PRD v0.37 D.3): the `pauseReason` and the `operator_escalation` `reason` of a park the phase review or the phase peer gate raised, with `planPhase` on both and on `inputQuestion`; the loop takes the `worker -> paused` edge of that name and the answer leaves `paused` for `worker` (`paused_resumed_phase_gate`) or `replan` |
| `review_contract_unrepaired` | the unreadable-verdict guard: the `guard` of a `review.contract_fault` event, the `reason` of its `review.retry` events, and the `review -> finishing` edge a spent outage budget takes (`failed`, `unreviewed`) |
| `review_findings_unusable` | the unusable-findings guard: the same (the `guard` of a `review.contract_fault` event, the `reason` of its `review.retry` events), for a legible verdict over an unusable findings channel |
| `rate_limit_ceiling` | the rate-limit-ceiling `ending` of a `failed` run (`ralphctl resume --rate-limit-wait +N` resumes it) |
| `provider_refused` | the refusal `ending` of a `failed` run, and the provider-refusal event's name |
| `stagnation` | the no-progress guard's name, recorded as the value of `blockerSignatureOrigins` |
| `timed_out` | besides the 0.35 state above, an `IterationResult` code: one iteration hit its own wall-clock cap |

The three `rejected_*` edges and the two dependency-graph pause names have no
0.36 meaning at all.

### 5.3 tasks.json

Written by `planning`, mutated by `worker` and `verify`, read by everything: the
agent-facing source of truth for what is left to do. The engine only ever adds
its own bookkeeping fields to it.

**Task 004 (requirement B, #202): two copies, one schema.** Every field below
describes the document's shape, which both copies share byte-for-byte at the
moment of any write. `RunDir.write_tasks()` lands the AUTHORITATIVE copy in
the record mount (`<config>/<run-id>/record/tasks.json`, bind-mounted at
`/var/lib/ralphd/record`; root-owned 0600 inside a root-owned 0700 directory
under the uid boundary, self-healed on every write — §5.1.1) and refreshes
this file, `tasks.json` at the run-dir root, as the agent-readable
VIEW (root-owned 0644, replaceable only by a directory-entry operation in
the agent-owned run root -- §5.1.1) -- what `ralphctl tasks`, the hub's task
table, the worker/steer prompts
and the steer hat's `context-read` tool all read, and a courtesy mirror
only: `RunDir.read_tasks()`/`read_tasks_result()` (the engine's own trust
decisions -- `GET /tasks`, `/status`'s task counts, criteria-edit detection,
the worker's own task selection) read only the protected copy, through the
same momentary root re-raise the write uses, so nothing an agent's own raw
file write could ever land in the view reaches a decision the engine makes.
Undoes back to the pre-task-004 single-file shape (agent-owned, no split)
the moment there is no uid boundary to raise into (`privsep.separated()` is
`False` -- the documented degrade, same as `write_root_owned_json`'s).

| field | type | meaning |
|---|---|---|
| `version` | int | plan schema version (`1`) |
| `goal` | string | one-line goal distilled from the PRD |
| `scope` | object | `{level: no-repo\|single-repo\|multi-repo, reasoning}` |
| `repositories` | array | repositories the plan works in |
| `discovered` | object | facts the planner learned about the workspace |
| `phases[]` | array \| absent | PRD v0.37 requirement A (#313): optional, planner-declared, in order -- the plan's **plan phases**. Absent on a plan with no phases, and a plan without it writes no `phases` key at all and behaves exactly as before the field existed. Each entry is `{id, title, reviewFocus, gate, rounds, startHead, records}`: `id` (`[a-z0-9-]+`), `title` and `reviewFocus` come from the proposal; the gate fields are the engine's own. Every phase except the last ends in a phase gate (a review scoped to that phase, which must pass before any task of a later phase is scheduled); the last phase has no gate -- the final review and the peer verdict gate still judge the whole PRD. A phased plan lists at least two phases: one phase is the no-phase plan, so such a proposal omits `phases` |
| `phases[].gate` | string | engine-owned gate state, `"closed"` at ingestion (`"reviewing"` and `"passed"` are the engine's later moves). Ingestion gives every phase `gate: "closed"`, `rounds: 0`, `startHead: null` and `records: []` and ignores any gate, rounds, head or records a proposal carries. Only the engine writes these fields, and it rebuilds them from the record on resume: a worker's raw write of `phases[].gate` lands only in the agent-readable view copy and is discarded exactly as its write of a task's `status` is, because the engine reads only the protected copy |
| `phases[].rounds` / `phases[].startHead` / `phases[].records` | int / string \| null / array | engine-owned gate bookkeeping: review rounds spent on the phase, the workspace HEAD recorded when the phase became the open phase (`null` until then), and the phase-review and peer verdict records. A phase may also carry an optional, additive `startRepoHeads` (`{"<checkout path relative to the workspace>": <sha or null>}`, written beside `startHead` under the same write-once rule, only on a workspace whose root is not itself a checkout); a plan 0.41 wrote has none and renders unchanged |
| `tasks[]` | array | the plan, in intended execution order |
| `tasks[].phase` | string \| absent | optional, planner-declared: the id of the plan phase the task belongs to. In a phased plan every task carries one; in a plan with no `phases` none does. `plan_ingestion.validate_phases` (called by `validate_proposal_shape`) refuses, each with its own message, (a) a `phases` that is not a list, an entry lacking `id`/`title`, or an `id` outside `[a-z0-9-]+`; (b) a duplicate phase id; (c) a task whose `phase` names no phase; (d) a phased plan with an untagged task; (e) a phase with no task; (f) a `dependsOn` edge from a task to a task of a later phase; (g) a single-entry `phases` list; (h) a `sweep: true` task outside the last phase. Planning is re-asked on a refused proposal like any other shape error |
| `cure-lineage.json` `planPhase` (phased plans) | string \| absent | PRD v0.37 requirement D.4 (#313): the plan phase a lineage entry belongs to. A phase-gate cure pass (`insert_cure_tasks(..., phase=<id>)`, §4.2) records its phase; a petition remedy records the petitioned task's phase (a remedy insertion spanning several donor phases appends one entry per phase, PRD v0.43 A.6); the final review's and the final peer gate's passes, which pass no phase, carry no key, and neither does any entry of an unphased plan. `_latest_granted_cure_pass` filters on it, so a phase's confirmation review reads only its own phase's passes and the final review only the passes with no `planPhase`. A phase cure round draws on the same per-approach `curePasses` / `gateCurePasses` allowance as the final review (§4.2) |
| `tasks[].phase` (engine-inserted tasks) | string \| absent | PRD v0.37 requirement A.4: a task the engine inserts into a phased plan inherits a phase, and an unphased plan never gets the key written by any insertion path. A **cure task** lands in the phase of the gate whose findings it cures (`insert_cure_tasks(..., phase=<id>)`); the final review's and the peer verdict gate's cure tasks, which pass no phase, land in the **last** phase, and so does a fresh re-take task (it takes its cure task's phase). A **remedy task** for a refuted petition lands in the phase of the petitioned task. The children of a worker `proposed_tasks` split (`insert_worker_split_tasks`) land in the parent's phase. A steer `task-insert` with no `phase` lands in the earliest phase whose gate is not `passed` (the last phase when every earlier gate has passed); a steer may name an open phase explicitly. A steer naming a phase whose gate has `passed` is refused, with a message naming the earliest open phase, and one naming a phase the plan does not hold, or any phase on an unphased plan, is refused too. A steer-inserted task's `dependsOn` edge onto a task of a later phase is dropped with a `task.dependency_edge_rejected` event. A cure task is not spliced before, and does not become a dependency of, the plan's last-code-touching task when that task sits in an earlier phase than the cure |
| `tasks[].id` | string | zero-padded ordinal, e.g. `"001"` |
| `tasks[].title` | string | imperative, one deliverable |
| `tasks[].status` | string | `pending` \| `in-progress` \| `awaiting-validation` \| `validated` \| `completed` \| `validation-failed` \| `failed` \| `skipped` \| `petitioned` \| `superseded` — every one of them declared in `engine.transitions.TASK_STATUSES` and in the task-status mini-FSM `TASK_STATUS_TABLE`/`TASK_STATUS_VIGILANT_DELTA` (rendered as a generated table and mermaid diagram in `docs/architecture.md`); `awaiting-validation`/`validated` (task 019, requirement F) are the vigilant mini-FSM's own claim/terminal pair, applied by the harness off a hat's declared transition, never written by an agent itself (see the note below the actionable-statuses paragraph); the ENGINE moves a task on its own, with no hat report and no operator ruling, in exactly three transitions: (1) `in-progress -> superseded` (v0.20 requirement B.1, #156, tasks 016/019), declared in both variants and written by `state.supersede_task()` at a forced split -- `superseded` is the one engine-forced STATUS (`transitions.ENGINE_FORCED_TASK_STATUSES`), terminal for scheduling from the moment it lands, and reportable by no hat and rulable by no operator (see the `superseded` paragraph below the doomed-plan one); and (2) `petitioned -> skipped` (PRD v0.42 requirement B.1, `transitions.ENGINE_SUPERSESSION_EXITS`), written only by `state.apply_petition_supersession()` when a `validated` task names the petitioned task in its `supersedes`: the skipped task records that successor as `supersededBy` and its dependents are re-pointed at it, and without such a validated successor the move is refused and only the operator exits apply (see "A petition a validated task supersedes is skipped by the engine"). `skipped` itself stays a status a hat may report and an operator may rule; this edge and (3) are the only moves out of `petitioned` that are the engine's own: (3) is the PRD v0.43 A.7 verdict of a pending form re-verification (`transitions.ENGINE_FORM_REVERIFY_EXITS`, written by `LoopSupervisor._decide_form_reverify`): `petitioned -> validated` when its one engine-run verify passes, `petitioned -> failed` when it rejects |
| `tasks[].successCriteria` | string | independently checkable, in natural language |
| `tasks[].description` | string | absent on a planner-authored task — engine-written the moment a cure task is built (`state.cure_task_from_finding`/`insert_cure_tasks`, v0.20 requirement E.2, #171, task 031): the curing finding's own `clause` + `evidence`, joined, human-readable context beside `successCriteria` rather than the criterion itself. The criterion is the finding's own `cured_when`, kept whole (after the lossless clause fold, never cut mid-clause); a finding with none (a pre-0.42 cure, or a direct caller) gets the fixed `state.CURE_CRITERIA_WITHOUT_CURED_WHEN` sentence, never text derived from `clause`/`evidence` (v0.42 A.1) |
| `tasks[].priority` | int | optional scheduler hint, missing means `0` |
| `tasks[].dependsOn` | array | optional task ids that must be `completed` first |
| `tasks[].orderingOnly` | array | optional, planner-declared (GH #209 defect 3): the subset of this task's own `dependsOn` ids that are pure ORDERING edges -- sequencing alone, producing none of the evidence this task's `successCriteria` reports on. Read only by `state._lane_evidence_record_chain` through `plan_ingestion.ordering_only_dependencies()`, which is what stops a cure pass dragging such a dependency from `validated` back to `pending` merely for sitting in a re-staled evidence record's `dependsOn` (measured in `selfdev-v022`: task `012`, landed and nightly-green, re-worked because record `013`'s criteria named an invalidated module). ABSENT MEANS "every edge produces evidence" -- the conservative reading, and the reason a plan written without the field behaves identically to one written before it existed. An entry naming an id this task does not depend on is refused at ingestion (`lint_proposal`); a task that names its WHOLE `dependsOn` set this way (v0.23 requirement F.2, #222, task 023) is still ACCEPTED but earns a `lint_proposal` WARNING naming the task, surfaced through the same `PlanIngestionResult.warnings` channel requirement F.1 (task 022) made a runtime consumer of -- never a refusal, since the semantic claim itself is uncheckable by any lint, which is why the field is DECLARED by the planner rather than guessed from criteria text, and why the bound on a wrong declaration is that requirement E.3's own re-open of the RECORD is untouched -- every pass, from any terminal status, with the cure edge landing on the record itself when no verification step was re-opened to carry it. The one consequence a planner takes on by declaring an edge: a declared ordering edge already at `failed`/`skipped` is not resurrected to `pending` by that re-open either, so the re-opened record is blocked on it until a re-point clears it (a worker's `proposed_task_updates`, an operator `steer task-update`) -- and once that record is the plan's whole actionable remainder, the doomed-plan net (`LoopSupervisor._doomed_plan_fault`, task 007/#99) handles the plan as an `unreachable` dead end (§4.6) rather than letting it starve into `stagnation`: a failed or skipped ordering dependency that leaves the plan unreachable after the record is re-opened leads to dead-end handling, and never to whole-result review -- an unreachable plan is not reviewed under either `dead_end` setting |
| `tasks[].estimatedIterations` | int | planner-annotated (v0.20 requirement D.1, #157), integer >= 1: how many worker iterations the planner expects this task to take. `plan_ingestion.normalize_task_estimated_iterations()` defaults a missing one to `DEFAULT_ESTIMATED_ITERATIONS` (1) at ingestion time, once, recording a warning that it defaulted -- the same shape `tier` normalisation above uses. It feeds the task's own progress budget (`state.task_progress_budget_estimate()`, requirement A.3/D.4): `estimatedIterations + 2`, so an un-annotated task's budget is `3`. `ralphctl tasks` prints this derived number as an ` (est N)` suffix on every task's row (not only the in-progress one -- contrast `progressBudget` below, which is a LIVE usage count against the same figure, scoped to whichever task is currently in-progress) |
| `tasks[].sweep` | bool | PRD v0.29 requirement B.1 (#280, task 003): optional, planner-declared -- this task's own deliverable is a whole-tier or CI-lane run over the final tree. Passed through ingestion unchanged (`plan_ingestion._TASK_PASSTHROUGH_FIELDS`); a value present but not a plain boolean (a string, an int) is refused by `validate_proposal_shape` at shape time, naming the field, before any lint runs. ABSENT MEANS "this task is not a sweep" -- the reading every plan written before the field existed still gets, and the one most tasks in a plan hold. The one place it is read is `state.insert_cure_tasks` (requirement B.2): the moment a cure pass -- review's own, the peer verdict gate's, or a REFUTED-petition remedy insertion, from any of the three callers alike -- inserts at least one cure task, every `sweep: true` task currently `validated`/`completed` is re-opened to `pending`, gains a `dependsOn` on every cure task that pass inserted, and has its pre-cure head recorded on the same `preCureHeads` path the `invalidates` walk uses, with one `cure.sweep_reopened` event naming it, its prior status and the cure task ids -- a sweep the SAME pass's `invalidates` walk already re-opened is not re-opened a second time, and still gets its one event; a sweep that is not yet `validated`/`completed` only gains the `dependsOn` edge, silently. This is the mechanism that keeps a plan's final sweep from staying `validated` at a tree a later cure pass moved past (#280) -- `invalidates` alone, naming other evidence a cure stales, never re-opens a sweep by itself; the engine re-opens every `sweep: true` task on its own. Cure-01-01 (PRD requirement B.2/B.5, DoD 2, #280): once re-opened, a `sweep: true` task is never a candidate for `state.records_pending_reconciliation`'s own completion-path restore (the `preCureHeads` row below) -- excluded outright, before any diff is computed, whatever paths the cure's own diff touches. A sweep's own `successCriteria` names an observable (a tier/CI-lane run), never a file, so the diff-vs-criteria substring check that restores an ordinary record could never recognise a cure that actually re-ran the sweep from one that only touched a test -- an un-filtered sweep would be restored to `validated`/`completed` at a tree it never re-measured, exactly the #280 failure this field exists to close. A re-opened sweep therefore stays `pending` until the plan's own scheduler picks it again, regardless of which trigger (B.2's own step or the `invalidates` walk) re-opened it. |
| `tasks[].validationAttempts` | int | failed verification verdicts so far; `VALIDATION_ATTEMPT_LIMIT` (3) forces `failed`. Reset to 0 when the engine reopens the task to `pending` for new work (a cure pass's `invalidates` walk: a lane-evidence record, its verification steps, or a reused re-take row) |
| `tasks[].priorValidationAttempts` | int \| absent | engine-written when such a reopen resets a non-zero `validationAttempts`: the count the task had spent before the reopen, kept for the audit trail |
| `tasks[].validationNotes` | string | what the verifier observed |
| `tasks[].verifyNotes` | array \| absent | v0.19 requirement A.2 (#154, task 005): a `verified` verdict's optional structured notes (each expected to be `{clause, observed, suggested}`, though only the outer array type is schema-checked), copied verbatim onto the task record by `_verify_task` in the SAME write that sets `status: "validated"` -- a verifier that judges a clause met only in form, not in substance, records the gap here rather than rejecting over it. Task 006 (requirement A.3, #155) appends the identical list, unchanged, to the run's own debt ledger (`RunDir.record_debt` -> `debt.json`/`debt.md`, §5.1) in the same pass; a `rejected` verdict or a non-list `notes` payload leaves `verifyNotes` unset and writes nothing to the ledger |
| `tasks[].failureKind` | string | engine-written on a `failed` task: `validation-exhausted` \| `requirement-unmet` (below) |
| `tasks[].criteriaFingerprint` | string | engine-written sha256 of `successCriteria` |
| `tasks[].criteriaEditedAfterValidationFailure` | bool | engine-written, sticky (§4.4) |
| `tasks[].tier` | string | optional, planner-annotated (task 013): one of `trivial`\|`normal`\|`hard` (§4.7); a missing or unrecognised value is normalised to `normal` at ingestion time, once, with a warning -- never left for a reader to default |
| `tasks[].effectiveTier` | string | engine-written (§4.7): this task's CURRENT tier, claimed equal to `tier` on first claim, escalated one rung per `validation-failed` re-claim, never de-escalated; absent on a task never yet claimed |
| `tasks[].tierLadderExhausted` | bool | engine-written, sticky (§4.7): set the moment a validation verdict comes back negative while `effectiveTier` is already `hard` -- there is nowhere left to escalate to |
| `tasks[].origin` | string | absent (planner-authored, the ordinary case) \| `"steer"` \| `"worker"` \| `"review-cure"` -- engine-written the instant a task is inserted OUTSIDE ordinary planning, never by the agent itself: `"steer"` (`TASK_ORIGIN_STEER`) the moment the `steer` hat's own edit inserts one (v0.14 requirement I, #98, task 013), `"worker"` (`TASK_ORIGIN_WORKER`) the moment an accepted `proposed_tasks` split proposal inserts one (v0.14 requirement N, #102, task 021). `state.is_steering_origin()`/`is_worker_origin()` are the one-place readers every surface that marks such a task (`format_task_status`, the CLI table, the hub row/dialog) calls, so an injected task is never indistinguishable from one the planner reasoned about. A worker-origin task also carries `tasks[].splitFrom`, the id of the task it was split out of. `"review-cure"` (`TASK_ORIGIN_REVIEW_CURE`, `is_review_cure_origin`) is the third such marker -- every task `state.insert_cure_tasks` writes, whether a cure task for a blocking finding, a re-take task for an `invalidates` path, or (#209 defect 4) a remedy task built from a REFUTED petition's `substance` remedy; the last of those also carries `tasks[].remedyFor`, the obligation text it was built from, stamped by `state.cure_task_from_finding` and by nothing else exactly as `splitFrom` is, and read back off disk as that insertion's own idempotence key. A task that REPLACES a cure -- its `tasks[].supersedes` chain reaches a review-cure task of the current cure pass (`state.current_pass_cure_task_ids`; ancestry from an earlier pass is stale) -- is a cure whatever its own `origin` (`state.is_review_cure`): the worker and verify prompts, the outstanding-cure guard and the confirmation review's `reopens` matching all call that one predicate, and a `reopens` naming a replacement resolves to the root cure. Two walks start from a replacement and must not be confused. *Historical reopen lineage*: only the first link -- from the replacement to the cure it replaces -- is resolved against the current pass; every later link (`reopensCureTaskId` to an earlier pass's task, that task's own `supersedes`) is history and is followed unrestricted to the original root (`state.review_cure_lineage_ids`, `root_cure_task_id`); it answers which finding a cure ultimately reopens and is never what a substitute is held to. *The A.4 carry rule* (PRD v0.43 A.4, `cure.criteria_carried`): a resolver or steer insert that replaces a cure carries the NEAREST review cure's effective `cured_when` into its own `successCriteria`, found along the `supersedes` chain only (`state.cure_replacement_chain_ids`), so a cure that reopened an earlier pass's finding supplies its own, later clause and the reopen history (`reopensCureTaskId`) is never followed to the original root. An applicable operator replacement ruling on a task of that chain (the nearest one, two hops included) supplies its text instead of the `cured_when`; a waiver carries nothing; and a clause already present verbatim in the criteria is not appended again (`state.carry_cure_criteria`, `state.effective_cure_criteria`). |
| `tasks[].formReverify` | object | optional, engine-written (PRD v0.43 A.7): `{obligation, remedy}` on a `petitioned` task whose petition review REFUTED with a `form` remedy -- a pending form re-verification, run by `LoopSupervisor._reverify_pending_form_remedies` before the petition hold check, any phase dispatch or any success; removed by the verdict (`validated` or `failed`) or when a settlement, supersession or operator status ruling cancels it. Absent on a 0.42 record |
| `tasks[].reopensCureTaskId` | string | v0.27 requirement B.5 foundation (#274): present only on a cure task built from a finding that itself carried `reopens` -- a confirmation review's own claim (B.1) that a listed prior finding is still open. Stamped by `state.cure_task_from_finding`, read back by `_review_cure_pass_available`'s identity-based comparison on a confirmation review (B.4, task 007, `state.root_cure_task_id`), which follows this field back to the cure task's own root finding rather than ever comparing a finding id's spelling or its `clause` text. Absent on every ordinary rejection-derived cure task, on every re-take/reopened-record task `insert_cure_tasks` also writes, and on a remedy task (#209 defect 4) -- exactly the same absence discipline `tasks[].remedyFor` above already holds to for the fields it does not apply to. |
| `tasks[].reviewProbes` | array of strings | v0.43 requirement A.2: present only on a review-cure task built from a finding whose probe directory (`<run dir>/artifacts/review-probes/<attempt>/<n>/`, `n` the finding's 1-based position in the review's findings list) held regular files when the cure was inserted, and on a task that replaces such a cure (`supersedes`; `state.carry_review_probes`): the absolute paths of those files, also listed in the task's `description` under `### Reviewer probes`. Absent otherwise -- the same absence discipline as `remedyFor`. Where the files come from: every runner start of a review-hat dispatch (the final review, a phase review, the mid-plan review and the bounded mid-run petition adjudication; not a peer verdict gate, which is a different hat) -- an infrastructure retry of the same iteration, a judge retry, a crashed attempt's re-ask and a contract re-ask of its reply each included (a contract re-ask that reaches the model, not a repair the engine takes from a fenced block of the reply's own text; the re-ask's directory starts as a copy of the probes of the original dispatch whose reply it repairs, never of an earlier re-ask's, and the review findings files (`review-findings.md`, `review-findings.json`) are put back before every re-ask as the original dispatch wrote them, byte for byte and each file on its own (content that is not UTF-8 is copied back, never decoded, and neither stops the other file or the re-ask) -- written from the bytes the ladder read from the original reply before any re-ask ran and read back after, so a put-back counts as done only when the files then hold exactly those bytes, whatever became of the on-disk snapshot in `<run dir>/artifacts/review-reask-origin/` (its manifest or a copy could not be written, or a re-ask wrote over it); that snapshot is kept while the ladder runs only for a process killed mid-ladder, put back at the next engine start (a snapshot a file could not be restored from stays for the start after), and is dropped when the ladder ends; the files are put back too when every re-ask fails, and a re-ask's reply that is accepted keeps its own rewrite -- so a file a discarded re-ask wrote, moved or removed, and a findings list it rewrote or deleted, never reaches a later re-ask or a cure, and its prompt says so, while a probe the accepted re-ask moves to a finding's corrected position stays with it through the phase record, a park and a restart) -- is given a fresh random attempt id -- never the iteration number, whose slot an interrupted iteration reuses -- and the probe directory `<run dir>/artifacts/review-probes/<attempt>/`, rendered in its prompt under `## Reviewer probes`; the id of the attempt whose reply the engine acts on (the latest start; after a contract re-ask, the re-ask that repaired the reply, or the original start when every re-ask failed) is kept in the one-line file `<run dir>/artifacts/review-probes/latest`, except that a petition-only adjudication start or re-ask gets a directory (and the path and position rule in its prompt) but never becomes `latest`: its replies create no finding-derived cure and supply no finding probes (a REFUTED `substance` remedy still inserts its remedy cure, `remedyFor`, which carries no `reviewProbes`), so they do not disturb the accepted attempt or the original finding positions a finding-derived cure reads; the review findings files (`review-findings.md`, `review-findings.json`) as the episode found them are held in `<run dir>/artifacts/review-channel-hold/` and put back when it ends (a file that was absent is removed), and a hold a killed process left is released when the next engine episode starts, so neither the adjudication's first call nor a re-ask of it can change which findings, or which positions, a later finding-derived cure reads, and its prompt says the reply is petition-only. That does not depend on the put-back: when a finding-producing review's reply is settled (its dispatch returned, and again when its contract ladder ended -- the final review, a phase review and the mid-plan review; never a petition-only dispatch) the engine records the review findings files as that review was accepted with them in `<run dir>/artifacts/review-accepted/`: a manifest (`held.json`) naming each file's SHA-256 is written first, then a copy of each file -- the original reply's bytes as the ladder read them when it acts on the original reply (every re-ask failed, whatever any put-back did), the answering re-ask's when it acts on a repaired one; and the original reply's files are only those its dispatch itself supplied (the accepted-dispatch isolation rule): as every review runner start begins the engine notes each findings file's bytes and identity (device, inode, modification and change times, size), and when a finding-producing dispatch returns a reply the engine acts on, a file its last start left untouched -- what an interrupted or infrastructure-retried start, a cancelled petition runner still unwinding or a killed process left there -- is removed from the sidecar and never recorded, so a rejection that writes no findings files supplies no findings, its contract re-asks start from none, and no finding-derived cure follows from it, in the same engine or after a restart; and a file it did change is its own only when no other writer of the findings files was alive at any moment while it ran -- another review runner start, a contract re-ask (a cancelled petition re-ask's runner is not stopped by the cancel and may still be running) or a contract ladder's thread, of this supervisor or of one started afresh over the same run directory in the same process -- else the dispatch's findings are recorded unavailable, as are a repaired contract re-ask's when another writer was alive while it ran, so a draft such a writer adds while the next review runs creates no cure and lists no probe, whether or not that review writes findings of its own (the isolation is promised only from writers of the running engine process whose review has not returned; it is not promised for a process that outlives its review or its engine, such as a hat a dead engine left running, whose late writes are a residual and are not tracked on disk); a contract ladder cut short by a cancel starts no further re-ask and puts nothing back after it (findings files that cannot be read when the start begins or when the dispatch returns are recorded unavailable; in a run directory no review dispatch of this engine has run in -- no `review-probes/` and no record, one a 0.42 engine wrote -- the files its first start finds are taken as they stand, while files present after a phase review cleared the record are never so taken), and the prompt of a finding-producing dispatch says only the findings files it writes are its findings -- and every finding-derived cure (the cure pass, the rejection's curability and ladder decision, a phase review's record and its markdown, the mid-plan review's cure) reads its findings and their original positions only from bytes matching those digests: the copy, else the live file while it still holds the same bytes. The live files are never read otherwise: when no bytes match -- the copy could not be written and a draft has since replaced the live file, the manifest itself could not be written, or the files a repaired re-ask started from could not be put back before it ran (recorded as unavailable, with a `review.accepted_findings_unavailable` event, as is a manifest that could not be written) -- the reader returns a contract error and no finding-derived cure is derived at all, so a draft a petition-only reply or a cancelled runner still unwinding wrote after the put-back, or one a put-back failed to replace, creates no cure and moves no probe, before or after a restart. A phase review that clears the findings files marks the record cleared; until the next review is accepted, and in a run directory with no record and no `review-probes/` (one a 0.42 engine wrote), the findings files are read as they stand, since no review dispatch of this engine has written them since, and a petition-only dispatch first records them as they stand before it runs (the probe attempt itself needs no `status.json` key and no event, so a run with no probes reads exactly as on 0.42), which is how a cure taken after a restart still knows the accepted attempt, and a phase review's record (`artifacts/phase-reviews/<phase>-r<round>-review.json`) carries it as `probeAttempt` beside `findings`. `review.md` tells review to copy the test proving blocking finding `n` into `<dir>/<n>/`, `n` being the finding's 1-based position in the `findings` list it writes; the engine keeps each finding's original position through the filtering of a cure pass (residual and waived findings), the phase record and an input park, with no schema field (`FINDING_SCHEMA` is unchanged), and ignores any other attempt's directory. A peer verdict gate's cure carries none. What the prompts say of them (built for the case, absent for a cure without probes; none names this repository's own test documentation or runner wrapper): the worker's `## Fixing a review finding` section is followed by a step telling it to commit the probes as regression tests in the project's own test layout with its own runner, and to rewrite a probe that asserts behaviour the PRD does not require, saying so in the commit message; verify's `## Checking the rule, not just the listed cases` section tells it to run those committed tests and reject when one fails or was never committed; a confirmation review's `## Confirmation review` section lists, under `### Reviewer probes of the previous pass's cures`, the previous granted pass's cure tasks that carry `reviewProbes` and tells review to run their committed regression tests before writing any new probe |

The harness picks the task before each worker iteration
(`engine.scheduler.select_next_task`): the first `validation-failed` task, else the first
`in-progress` one, else the first `pending` task whose `dependsOn` are all
satisfied (`state.task_dependency_satisfied`: `completed`, `validated`, `superseded`, or a
`petitioned` task settled by a waiver or a CONFIRMED adjudication), breaking ties by highest `priority` then list order. A plain
linear plan omits both optional fields entirely. Those three statuses —
`TASK_ACTIONABLE_STATUSES` — are what "a worker iteration could still act on
this" means, in one place; `completed`, `skipped` and `failed` are resolved as
far as the worker loop is concerned, whether or not the requirement behind them
was met.

**The task-status mini-FSM (task 019, requirement F, #60 pillar 3).** A task's
`status` is a small declared transition table of its own
(`engine.transitions.TASK_STATUS_TABLE` / `TASK_STATUS_VIGILANT_DELTA`,
mirroring the run's own step-state table, §4.1) — a status change is something
the *harness* applies at a hat's step transition, off that hat's own reported
outcome, never a report card an agent writes into the record directly. The
vigilant variant inserts `awaiting-validation` as the worker's claim state (in
place of claiming `completed` outright) and `validated` as the terminal verify
grants — both join `TASK_COMPLETION_STATUSES` (`validated` only) and stay out
of `TASK_ACTIONABLE_STATUSES` (`awaiting-validation` is waiting on verify,
`validated` is done); the non-vigilant variant never produces either. A status
reported that the declared table does not permit for the task's current status
is refused the same way any other malformed hat payload is (§4.3's contract
enforcement) — re-prompted, then scored an agent fault once retries run out,
not silently applied "just in case". As of task 019, the mechanism was proven
end to end only through the generic hat fallback (§4.1's synthetic/future
states); `worker`'s own per-task claim and `verify`'s own `verify`-contract
path (§4.3) were deliberately left untouched there. Task 116 is that
cutover: `worker`'s reported `{"verdict": "complete", "task_id": ...}` now
goes through this SAME `_apply_reported_task_status` mechanism, moving the
assigned task to `awaiting-validation`/`completed`; `verify`'s applied
`validated`/`validation-failed`/`failed` already went through it from task
019 itself (verify never had a separate, legacy write path to retire). The
only claim left outside this table is the whole-plan
`"plan_complete"` verdict (§4.3, retiring the `<promise>COMPLETE</promise>`
sentinel, v0.14 requirement O), which ends the worker loop
rather than moving any one task's status and so has nothing in
`TASK_STATUS_TABLE` to route through.

**The two meanings of `failed` (task 024, #33).** `failed` used to mean both
"a verifier judged this requirement unmet" and "the engine consumed the last of
this task's validation rounds", so a task record could not be read without a
human explaining it. The distinction is *not* a sixth status — `skipped` already
exists and every surface that counts statuses would have to learn one — but a
single engine-written label beside it, `failureKind`, with two values:

| `failureKind` | written when | means |
|---|---|---|
| `validation-exhausted` | `_verify_task()` sees `validationAttempts` reach `VALIDATION_ATTEMPT_LIMIT` (§4.4) | the validation rounds are used up; whether the requirement is met is *unknown* |
| `requirement-unmet` | an agent marks a task `failed` itself | a judgement that the requirement was not met |

`state.task_failure_kind()` is the one reader, and it is a function rather than a
field read because of migration: a `tasks.json` written before this label existed
has no such key, so the kind is **derived** from the evidence already on the
record — at or past `VALIDATION_ATTEMPT_LIMIT` recorded rounds reads as
`validation-exhausted` (the only way the engine itself ever wrote `failed`),
anything else as `requirement-unmet`. An unrecognised value is read the same way,
so a garbled label can neither crash a reader nor invent a third meaning.

**Why the vocabulary is load-bearing: a `failed` task used to be able to strand a
whole run.** `worker.md`'s completion signal recognises only `completed` and
`skipped`, so with a `failed` task in the plan the whole-plan claim (§4.3) is
never legitimate — and from task 046 (#55) the engine refuses one rather than
taking the worker's word for it (§4.3) — the run never reaches `review`, and the
stagnation guard
eventually replans the wave against an already-finished repo — the `043d`
incident, four iterations and two steering notes, resolved only by an operator
hand-editing the record. The worker's two honest resolutions (carve the residual
gap into a new task, or relabel `skipped` with a justification that does not
claim the criteria were met) are in `worker.md`, and both change `tasks.json`.
The `failed -> skipped` relabel is itself a DECLARED CONTRACT-CHANNEL move, not
a direct edit: the worker reports `{"task_status": "skipped", "task_id": ...,
"justification": ...}` alongside its ordinary verdict in the same last-line JSON
reply, and the harness -- never the worker -- applies the move and writes the
justification into that task's own `notes` field in the same write, exactly as
the per-task and whole-plan claims above go through `_apply_reported_task_status`
rather than a raw `tasks.json` write. Relabelling to `skipped` never manufactures
an unmet dependency's satisfaction: `skipped` is not in
`TASK_DEPENDENCY_SATISFIED_STATUSES` (`completed`, `validated`) any more than
`failed` was, so every task whose `dependsOn` names the relabelled id stays
blocked exactly as before the relabel -- clearing that takes a `dependsOn`
re-point, or a planning/replan pass. The engine writes a re-point itself on three
paths that need no agent at all (the third, v0.43 A.6, is a single resolver or steer replacement of a `failed` or `petitioned` task, which takes over its dependents): `state._repoint_dependents_onto_cure_task`
(from `insert_cure_tasks`, whenever a blocking finding names the dead task) and
the CONFIRMED-petition path. An operator's `steer task-update` writes one too,
and that is what both of #209's own observed incidents were cleared by. The
residual none of those reaches -- a doomed dependent with no cure task to be
re-pointed ONTO, whose replacement is a sibling that already exists -- is the
worker's own optional `proposed_task_updates` contract field (#209 defect 7):
`dependsOn` only,
never a status, a title or a `successCriteria`; standing granted solely by
`state.task_blocked_by`'s own derivation over a `pending` task, so the harness
decides what is unschedulable and the worker only repairs what it has already
called so; drops only `failed`/`skipped` edges, and at least one of them, since
an entry that drops none leaves the task exactly as blocked as it found it; the
replacement may name no `failed`/`skipped` task at all; mandatory `reason`,
recorded on the task's own
`notes` and on `task.dependency_repointed`; no cycle and no unresolved id (the
shared `plan_ingestion.validate_dependency_edges`, whose one rejected edge
refuses this caller's WHOLE array rather than being dropped from it); bounded
per approach by `worker_repoint_budget_per_approach`; and applied by the
harness through `state.apply_worker_dependency_repoints`, never by the agent's
own `tasks.json` write. An UNGUARDED guess at the graph from a worker iteration
is still exactly what that guard set exists to prevent -- the lint can check
the graph's shape but never the semantic claim that the new edge carries the
dead one's work, which is why the `reason` and the audit event are mandatory,
and why a refused or over-budget re-point leaves the doomed set where it stood,
reported in the notes file and nothing more.

So the engine gives the worker exactly one iteration to apply one of its two
honest resolutions above and then acts itself:
`LoopSupervisor._unresolved_failures()` reports the `failed` tasks of
a plan with nothing actionable left in it, and the worker loop routes to `review`
— entry to review only, the reviewer still decides the verdict — instead of
stagnating, provided no task is blocked behind a dead one (a plan that holds a
blocked task is an `unreachable` dead end, §4.6, never reviewed). Both kinds of `failed` route, because both block the worker's
signal identically and the reviewer is the right judge of either. Task 003
(#166) reuses this SAME `_unresolved_failures()` check one layer up: a
`plan_complete` claim (§4.3) refused for no reason other than this exact
shape -- nothing else actionable, at least one `failed` -- is routed to
`review` with `blocked_with_failures` directly out of the contract-dispatch
site itself, never through `enforce_contract`'s re-ask ladder, so the same
plan shape reaches the same verdict whether the worker noticed it (an
honest `plan_complete` attempt) or simply ran out of iterations first (the
end-of-loop routing above).

**A doomed plan gets the same routing, one hop earlier (v0.14, requirement D, #99).**
`_unresolved_failures()` just above is itself dependency-blind: `state.task_is_actionable()`
reads `status in ("pending", "in-progress", "validation-failed")` with no regard for
`dependsOn`, so a `pending` task whose own dependency chain is dead (unsatisfiable per
`state.task_blocked_by()`'s doomed-set fixpoint) still reads as actionable — the routing
above never fires, the plan starves through three no-progress worker iterations, and it
lands on `stagnation_exhausted` (§5.3) with the wrong cause recorded: the plan did not
stagnate, it became unreachable. `LoopSupervisor._doomed_plan_fault()`, checked from the
same worker-dispatch site the routing above lives at and BEFORE any worker iteration for
the pass is dispatched, asks a narrower question than `blocked_by` alone: does the doomed
set cover the ENTIRE actionable remainder, not merely a subset? A doomed subset with real
work left is untouched by this — the ordinary per-task blocked-notes/stagnation machinery
still governs exactly as before this requirement. When it does cover the whole remainder,
the loop emits a `log` event (`level: error`) carrying `doomedTaskIds` (the full doomed
set, not only its actionable subset), `deadAncestorIds` (every `failed`/`skipped` task
reachable by walking `dependsOn` back from a doomed task — the actual dead root cause,
as opposed to `blocked_by`'s own per-task lists, which stop at the first doomed hop) and
`planUnverifiable: true`, then handles the plan as an `unreachable` dead end (v0.41 A,
§4.6): it is recorded, handed to the dead-end handling and never reviewed. Before v0.41 it took
the declared `doomed_plan_unverifiable` edge straight to `review`; the edge stays declared in
`transitions.TABLE["worker"]` but the loop no longer takes it.

**A `petitioned` dependency is held, not doomed (v0.19 requirement C.1, #149,
task 013).** `state.task_blocked_by(..., include_petitioned=True)` widens the
harness-derived `taskBlockedBy` map (`{task id: [dead/doomed ancestor ids]}`,
above) with a second, unrelated cause: a task whose `dependsOn` names a
`petitioned` task DIRECTLY (one hop only, never propagated through the doomed
fixpoint) is included too, with that ancestor as its cause. `petitioned` is
deliberately never added to `dead`/`doomed` itself -- an open petition can
still resolve (REFUTED with a `substance` remedy moves it to `failed` with the remedy, which dooms its
dependents unless a cure task re-points them; REFUTED with a `form` remedy leaves it `petitioned` until its form re-verification validates or fails it; CONFIRMED leaves it `petitioned`
and settles it in place, so its dependents' edges stand and are satisfied, see
"A settled `petitioned` task satisfies its dependents" below) -- so treating it as
permanently dead here would make `_doomed_plan_fault`'s "nothing can ever move
this plan again" verdict fire on a plan that is merely holding for an
adjudication. `include_petitioned=True` is opt-in, `False` by default, so doom
detection itself is untouched; the four display surfaces that DO pass it are
`ralphctl tasks`, `GET /tasks`'s `TasksRead.blocked_by`, the hub's
`ui_server._with_task_blocked_by`, and `worker.md`'s own prose naming the same
map for the fourth (a worker reading its own blocked dependents).

**A settled `petitioned` task satisfies its dependents (v0.38, #306, #320).**
A `petitioned` task is *settled* when any one of three sources covers it: an
applied task-level operator waiver (`ralphctl amend <run> <task> --waive`; the
last criteria ruling -- a waiver or a criteria replacement -- recorded against
the task is the operator's current word, so a later replacement revokes the
waiver while a `--status` ruling, which carries no criteria text, never does,
whether or not the engine applied it; a ruling pinned to another approach does
not bind this one), a run-level
clause-bound waiver (`<run>/waivers/`) whose clause matches the obligation the
task's petition carries (`petitions.task_petition_obligation`, the same
substring-either-direction match a CONFIRMED adjudication uses), or a CONFIRMED
adjudication of that obligation (`petitions.petitioned_task_accepted`; a
tampered adjudication record counts as empty). A settled task keeps the status
`petitioned` -- a waiver is not a status change -- but it reads as a satisfied
dependency and never blocks `plan_complete` or a terminal-success verdict.
The rule lives in one place beside `TASK_DEPENDENCY_SATISFIED_STATUSES`:
`state.task_dependency_satisfied(task_id, status, settled)` is the predicate and
`state.settled_petitioned_task_ids` derives the settled set from the three
sources. `scheduler.select_next_task`/`pending_candidates` (through `settled`),
`state.task_blocked_by` (a settled task is no cause and no member of the
`include_petitioned` hold), the petition-held hold in
`_step_worker`, `LoopSupervisor._outstanding_for_completion` (through `_review_ready_blockers`, the `plan_complete`
check) and `_terminal_success_blockers` all read it through
`LoopSupervisor._settled_petitioned_ids`. An unsettled petitioned dependency
still blocks its dependents, and `skipped` keeps its meaning ("dead"): it still
satisfies nothing, waiver or not.

**A held petitioned task is adjudicated at once, and parks the run when the
judge cannot settle it (v0.38 A.4/A.5, #306, #320).** When every actionable
remaining task waits only on unsettled `petitioned` tasks, directly or through a
chain of dependents (some of the remainder may instead wait on a dead task),
`_step_worker` runs
`_maybe_run_midrun_adjudication_episode` on the FIRST hold, before it spends any
no-task worker iteration. The episode's adjudications apply as before: CONFIRMED
settles the task, and REFUTED moves it to `failed` with its remedy (a `form` remedy instead records a pending re-verification the next pass runs, A.7). When the
episode moved the plan (the hold released, or its held set changed) the loop
re-selects in the same pass, so a CONFIRMED outcome starts the first dependent
without a no-task worker iteration in between. The hold is the set of unsettled
`petitioned` tasks the remainder waits on, compared by id and status, never the
raw blocker ids: a REFUTED outcome that moves the held task to `failed` keeps its
id among the blockers, but the hold is gone, so the loop re-selects (the failed
dependency is then handled like any other dead dependency) and never parks. When the judge had its shot (the
episode ran, or this process already gave the same open petitions theirs) and the
hold is unchanged -- no adjudication, or one that did not touch the held tasks --
the run parks: `status.json` `state: "awaiting_input"`, `pauseReason:
"petition_hold"`, `inputQuestion.kind: "petition_hold"` (`trigger:
"petition_hold"`, `judge: null`, `expiresAt: null`, `onTimeout: "never"`). The
park does not route to the final review, and emits no `operator_escalation`
event with an `approach` field. `inputQuestion.heldTasks` has one entry per
petitioned task (`taskId`, `title`, `petition` -- `obligation`, `type`,
`evidence`, or `null` -- and `dependents`, every actionable task that waits on it
directly or through a chain, a task that also waits on another petitioned task on
a different branch included), and `inputQuestion.text` names each
task, its petition, its dependents and the three operator rulings, in this
order (v0.42 B.2), followed by a bare `answer`: `ralphctl amend <run> --waive
<task> <reason>`, `ralphctl amend <run> <task> --status validated|skipped
<reason>` and `ralphctl amend <run> <task> --reopen --file <ruling>`. The first two
only record a ruling, so a bare `ralphctl answer <run>` follows them; a reopen of a
held task (one `inputQuestion.heldTasks` names) releases the park itself, a reopen of
any other task leaves it parked, and `ralphctl abort <run>` ends the run without an
answer. The park's log line, the held-plan notification and the
refusal of a bare `unpause` name the same forms in the same order. `amend
--waive`/`--status` write the ruling file on the host and never apply it (their
only engine call is the read-only legality check `GET
/tasks/{task_id}/status-ruling` a `--status` ruling makes while the record is
unreadable), so that answer is two steps: record the ruling, then `ralphctl
answer <run>` with no options, which releases the park (`input.answered`,
`outcome: "petition_hold_released"`) so the loop re-reads the plan and applies
the ruling at its next boundary. A `--reopen` ruling is the one exception: the
engine applies it itself (`POST /reopen`, which `amend --reopen` rings, or the
next step boundary or engine start), and an applied reopen of a held task
releases the park on its own, with the same `input.answered` event and no
`answer` needed (v0.42 B.3, below). Both releases share one answer contract (`POST /answer`, docs/api.md): a non-empty `waive` or `accept`, any `cureRounds` or `approaches` value (`0` included) or `secretHandled: true` is refused (`409`, nothing written, still parked); unknown keys, `secretHandled: false`, a `null` or `[]` value and a `name` sent without a `note` are ignored, while a non-empty `note` is recorded as a ruling under `rulings/` once the answer is accepted (v0.42 B.5; the response and `input.answered` carry `rulingFile`) and a note that is not a non-empty string refuses the answer with the park held (`409`, nothing written) -- the same holds on a `dead_end` and a `secret` park; the `200` response is exactly the `input.answered` payload (`outcome`, `kind`, `approach`, plus `heldTaskIds` on the petition hold), with no `judge`, waiver or `inputAnswer`, and with `rulingFile` exactly when the answer carried a `note`. A bare `ralphctl
unpause` is refused with the same three rulings named, and a hold the ruling did
not move parks again without a second adjudication. A restarted engine over the
park resumes at `worker` (`paused -> worker`, guard `paused_resumed_petition_hold`).
A hold with no open petition to adjudicate at all (a `petitioned` task whose
petition is not on file) cannot be settled by the judge either, so it parks
`petition_hold` the same way on that first pass: no no-task worker iteration is
dispatched and the final review is not reached. The engine reads the hold through
`state.task_blocked_by_chain`, which lists for each held task every unsettled
`petitioned` or dead root it reaches across all of its `dependsOn` branches (the
display surfaces keep the one-hop `taskBlockedBy`). The open phase's gate counts
as a dependency (v0.37 B.1): a `pending` task of a later phase is never scheduled
while that gate is closed, and the gate cannot pass while a task of the open
phase is held, so the later-phase task is held by the same roots with no
`dependsOn` edge naming them, and is listed among their `dependents`. A
later-phase task already claimed (`in-progress`, `validation-failed`) is not
gated, and with no held open-phase task the gate adds nobody. The hold needs at
least one unsettled `petitioned` root: a remainder held only by dead roots is
not a petition hold and never parks `petition_hold`. The one exception is a hold on
a state a deferred VERIFIED of this approach already judged (equal review state
key, B.2): the worker spends no no-task iteration and goes straight to `review`
(guard `petition_held_no_task_bound`), which parks `verified_unchanged` without
dispatching the review hat. That exception, and the bounded no-task route to
`review`, apply only to a plan with no blocked task: when some of the remainder
waits on a dead task instead, the exit towards review finds it and the plan is
an `unreachable` dead end (§4.6), never reviewed, under both `dead_end`
settings.

The `taskBlockedBy` overlay reads the same rule on every surface, so a settled
task is never shown as a blocker its dependent has already been scheduled past.
`GET /tasks` derives the settled set with the run's own approach
(`RunDir.current_approach`, status.json's `approach`, the value the loop judges
an approach-pinned waiver against) and publishes it as
`taskSettledPetitioned`; the hub's live path re-derives `taskBlockedBy` from
that field. The two read-only on-disk paths -- `ralphctl tasks`' fallback when
the run's API is unreachable and the hub's on-disk table -- hold neither a
`RunDir` nor the adjudication MAC key, so they call
`state.settled_petitioned_task_ids_on_disk`: both waiver kinds are read exactly
as the engine reads them (`<config>/amendments/` and `<run>/waivers/`), the
approach is status.json's, and CONFIRMED adjudications come from
`petitions.confirmed_obligations_on_disk`, which makes every check the engine
can make without the key (no tamper event in `events.jsonl`, a well-formed
record, a matching unkeyed digest, a record MAC equal to the last
`petition_adjudications_recorded` witness) and reads any failure as no
CONFIRMED obligation. That reader writes nothing and feeds the display only;
the scheduler, the holds and plan completion use the keyed engine reader. The
hub's per-run on-disk cache is keyed on the waivers dir, the amendments dir
and the adjudication record as well as `tasks.json`, so a waiver recorded
after the last plan write shows on the next poll.

**A `petitioned` task reaches `validated` or `skipped` only through an operator
ruling, the engine's own supersession skip, or the engine's own verdict on a
pending form re-verification (v0.38, #306, #320; PRD v0.42 requirement B.1; PRD
v0.43 requirement A.7).** The task-status table lists no successor of
`petitioned`, so a worker's or verify's report of `petitioned -> validated` or
`petitioned -> skipped` is refused in both variants. There are two exceptions
that need no operator ruling, and only the engine takes them. When a
`validated` task names the petitioned task in its `supersedes`,
`state.apply_petition_supersession` moves it `petitioned -> skipped`
(`transitions.ENGINE_SUPERSESSION_EXITS`), records the successor as
`supersededBy` and re-points the task's dependents at it (see "A petition a
validated task supersedes is skipped by the engine" above). When the task
carries a pending form re-verification (a REFUTED adjudication with a `form`
remedy, below), `LoopSupervisor._decide_form_reverify` moves it
`petitioned -> validated` when that one engine-run verify passes, or
`petitioned -> failed` when it rejects (`transitions.ENGINE_FORM_REVERIFY_EXITS`;
see "A REFUTED petition with a `form` remedy is re-verified, not failed"
above). Without a validated successor or a pending form re-verification, the
operator exits below are the only way out. A REFUTED adjudication with a
`substance` remedy (the default `remedy_type`) moves the task to `failed` with the
remedy on `validationNotes` (`petitions.apply_refuted_petition_adjudications`).
A REFUTED adjudication with a `form` remedy does not fail it (PRD v0.43 A.7):
the task stays `petitioned` and carries a pending form re-verification
(`tasks[].formReverify`, `{obligation, remedy}`, written to `tasks.json` so it
survives a restart; see "A REFUTED petition with a `form` remedy is re-verified, not failed" above). A CONFIRMED adjudication
does not move the task: `petitions.apply_confirmed_petition_adjudications`,
run in the same pass that records it, leaves the matching task `petitioned`,
appends the adjudication to its `notes` and leaves every dependent's
`dependsOn` edge in place, so the task is settled under the rule above and its
dependents are scheduled through that edge. A `replacement_task_id` on the
entry that names a task in the plan is added to each dependent beside the
settled edge (`task.dependency_repointed`, `source: "cure-insertion"`,
`removed` empty). An operator status ruling (`ralphctl amend <run> <task> --status
validated|skipped`, applied through `state.apply_task_status_change` with
`source="operator"`) takes either move, in the base and the vigilant table
alike (`transitions.OPERATOR_TASK_STATUS_EXITS`, read by
`is_legal_task_status_transition(..., operator_ruling=True)`), and emits
`amendment_status_applied`. The same ruling source may also take the un-reopen
edge out of `pending` for a task a cure pass re-opened -- one present in
`status.json`'s `preCureStatuses` -- so an operator `--status validated` ruling
on a re-opened task is applied (and emits `task.un_reopened`, `source:
"operator"`); the un-reopen guard still refuses the same move from every hat and
for an operator ruling on a task no cure re-opened. `ralphctl amend --status`
asks the same check (`state.task_status_change_refusal`) against the
authoritative record (`~/.ralphd/configs/<run>/record/tasks.json`; the run dir's
`tasks.json` is its mirror and never decides a refusal) when it records a
ruling, and refuses an illegal one with exit 2, the engine's reason and no
ruling file; while a live run holds the record unreadable from the host, the
live engine decides instead (`GET /tasks/{task_id}/status-ruling`, read-only,
the same legality check against the engine's own record, answering `503`
rather than deciding when that record cannot be read current, even with a
last-good copy at hand, and writing nothing, not even that copy), and when the
engine cannot supply an authoritative decision `amend` fails with nothing
recorded; a task whose record `status` is not a status string (`null`, a
number) is refused as `illegal transition`, at the door and by the applier
alike, and an id the record does not hold is refused unless `--force`; a ruling the engine
refuses later, because the task moved, emits `amendment.refused` and stays
visible in `ralphctl amend <run> --list` (`refused: <reason>`) and `ralphctl
status` until a later ruling for that task is applied -- later in recording
order (the ruling file's sequence number), taking effect as
`amendment_status_applied` or `task.un_reopened` (both name the ruling
`file`); the engine does not re-report a superseded ruling it refuses again
(`state.ruling_superseded`).

**An operator reopens a `failed` or `petitioned` task (v0.42 B.3).**
`ralphctl amend <run> <task> --reopen --file <ruling>` is the only path back to
`pending` out of those two statuses (`failed -> pending` and `petitioned ->
pending` are not edges of `transitions.TASK_STATUS_TABLE`). It records a `mode:
reopen` amendment -- the file is the task's replacement criteria -- and the
engine applies it
(`state.apply_amendment_reopen_rulings`, called at the same step boundaries and
engine start as the status rulings, and by `POST /reopen`, which the command
rings once, best effort, after recording): one write that sets the task
`pending`, `validationAttempts` to `0` (the spent count kept as
`priorValidationAttempts`), drops `failureKind` and `tierLadderExhausted`, and
sets `successCriteria` to the ruling with `criteriaFingerprint` and
`criteriaOfRecord` moved with it, then emits `task.reopened`. A `dead_end` or
`petition_hold` park that names the task is released by the reopen itself, as a
bare `answer` releases it; when that happens at engine start (the rulings are
applied before `_resume_point`), the episode starts at the worker, never at
`paused` or review. The judges' amendment context
(`_operator_amendment_review_context`, review and the peer verdict gate) renders
a reopen ruling as a `REPLACE` ruling only once the engine applied it
(`state.reopen_applied_files`, the `task.reopened` events): a refused or
undecided one is not shown and does not withdraw an earlier ruling on the task.
A second exhaustion after the reopen is detected as a
new dead end (`task.reopened` makes `_dead_end_seen_exhausted` forget the task,
here and after an engine restart). The engine decides each ruling file once --
applied (`task.reopened`) or refused (`amendment.refused`, `mode: "reopen"`,
the reason naming the status) -- across restarts, and does not apply a ruling
recorded against another approach. The command refuses, exit `2` and nothing
recorded, a task that is in any other status (the refusal names it), takes only
a task id and `--file`, and decides on the authoritative record as `--status`
does.

**`superseded` unblocks its own dependents and never strands plan completion
(v0.20 requirement B.1, #156, task 016).** A forced split -- triggered when a
task's own progress budget (§5.2's `progressBudget` field, above) is spent
with no `proposed_tasks` split arriving to relieve it -- moves the exhausted
parent to `superseded` and inserts its child(ren) with the parent's own
`dependsOn` inherited onto every one of them (task 016's fold,
widened by task 017 to resolve a WORKER-proposed split's `dependsOn` against
the live `tasks.json`, not only the batch just proposed). `superseded` joins
`TASK_DEPENDENCY_SATISFIED_STATUSES` alongside `completed`/`validated` --
deliberately, not `TASK_STATUS_TABLE`'s wider membership, this one tuple is
about what "downstream is unblocked" means -- so a task whose `dependsOn`
names a now-`superseded` parent reads schedulable, never doomed the way a
`failed`/`skipped` ancestor would leave it: the parent's obligation moved to
the child, it did not die. It joins `TASK_COMPLETION_NONBLOCKING_STATUSES`
for the identical reason `awaiting-validation` is in that tuple: a
steering-origin task that gets force-split must not hold the whole-plan exit
gate open forever waiting for a status (`superseded`) that has no further
transition to reach. And it joins `TASK_TERMINAL_STATUSES` alongside
`petitioned` -- terminal here means "nothing further moves it on its own",
not "the plan is done" -- so `state.task_is_terminal()` and every counts
surface treat a `superseded` parent as settled without ever reading it as a
failure. `superseded` is a declared TARGET in the task-status mini-FSM --
`in-progress -> superseded`, present identically in both variants (a spent
budget is not a verification concern), which is what makes the engine's own
write legal against the same table every other status move is checked
against and legible to every reader of it (`ralphctl doctor` diagnoses a
`superseded` record as a known status; `docs/architecture.md`'s generated
task-status table and mermaid diagram both show the edge). Declared is not
claimable: `transitions.ENGINE_FORCED_TASK_STATUSES` names `superseded`, and
two refusals derive from that one tuple -- `task_status_report_errors`
refuses any REPORTED `task_status: "superseded"` (so neither a hat's contract
channel nor `apply_task_status_change`'s operator/steer callers can take it),
and `ralphctl amend --status` validates against
`OPERATOR_RULEABLE_TASK_STATUSES` (`TASK_STATUSES` minus exactly that tuple)
so a status ruling naming it is rejected on the host before a file is
written. The engine forces this move itself, at the one moment a progress
budget is spent with nothing to relieve it, and an operator never rules a
task superseded by hand.

**Stagnation replans on every approach through one declared FSM edge (v0.36
requirement F.1).** `docs/architecture.md`'s generated transition table carries
`worker -> replan` on guard `stagnation_exhausted` and no `worker -> paused`
edge for stagnation. The edge is taken by a stalled approach whether or not it
progressed (a workspace commit, or a `superseded` task left behind -- the
stagnation `log` event records which as `approachProgressed`), and by a SECOND
budget exhaustion: a `superseded` parent's own split child spending its own
`progressBudget` too is archived and replanned instead of forcing a further
split, naming that child on the `log` event's `exhaustedSplitChild` field.
Because the guard's NAME under-states what it fires on, its condition is
declared as data (`transitions.GUARD_CONDITION_NOTES`) and rendered into
`docs/architecture.md`'s generated step-state table block under "Guards whose
declared condition is wider than their name". The graph-fault edges
(`unschedulable_task_graph`, `graph_fault_excluded_from_charge`) are declared
and rendered the same way.

**No status for "landed short of the letter" (v0.14, requirement F, #99 suggestion 3, #51).**
Issue #99's third suggestion was a status that satisfies dependents while recording a
shortfall -- the case where the substantive work landed but one stated property
did not, which `skipped` overstates as loss and `completed` overstates as full
delivery. The decision is to leave `TASK_STATUSES`, `TASK_STATUS_TABLE`,
`TASK_DEPENDENCY_SATISFIED_STATUSES` and `state.task_counts()`'s mapping
unwidened for THAT case (the vocabulary was eight terms when this was decided;
`petitioned` (#114) and `superseded` (#156) have since joined it for two
different reasons, neither of them this one), and to name `ralphctl amend --status` (requirement E,
`state.apply_amendment_status_rulings()`) as the sanctioned resolution instead: an
operator who judges a task's shortfall honest, not disqualifying, rules it
`completed` (or any other legal transition) through that channel, in the
operator's own words in `validationNotes`, without the engine ever having to
guess the distinction from an agent's report. Adding a term for it would not stop
at the enum -- `TASK_STATUS_TABLE`'s transitions, the counts mapping, `worker.md`'s
and `verify`'s completion contracts, and every hub/CLI label that renders a
status would all have to move with it, on the strength of one nine-issue wave's
need. That blast radius is exactly how a vocabulary ends up with two words for
the same thing, which is what #51 was filed to prevent by asking that this
choice be made explicitly rather than left implicit. So the widening is
deferred, not merely postponed by omission: E already gives an operator a way
to say "this landed short of the letter, and I am ruling on it" without a new
word, and a future wave that finds E insufficient in practice -- not in theory --
is the one that should reopen this paragraph.

```json
{
  "version": 1, "repositories": [], "discovered": {},
  "goal": "Make infra faults never cost the job an iteration",
  "scope": {"level": "single-repo", "reasoning": "one python package"},
  "tasks": [
    {"id": "001", "status": "completed", "priority": 0,
     "title": "Classify a non-empty error_message as a failure regardless of exit code",
     "successCriteria": "classify_fault() no longer returns None when error_text is non-empty and exit_code is 0; new tests in tests/unit/test_fault_classifier.py green.",
     "criteriaFingerprint": "adda90a2529488a8138181f79e1f49964451e6e73facbcdf4ba726f29bcb786f"}
  ]
}
```

Task status counts are derived, never stored: `state.task_counts()` maps statuses
to the published keys (`in-progress` → `inProgress`, `validation-failed` →
`validationFailed`) in one place, so the engine and the host-side fallback can
never disagree about the same file.

**Counting both meanings of `failed` (task 025, #33).** A failure kind is not a
status, so it gets no status key of its own: both kinds keep counting under
`failed`, and the breakdown travels as the **sub-counts**
`failedValidationExhausted`/`failedRequirementUnmet` beside them
(`state.TASK_COUNT_SUBKEYS`, present only for the kinds actually in the plan).
Two invariants hold for every plan, including one written before the label
existed (the kind is derived, above):

* the status keys sum to `total` — what "the tallies add up" means, and the
  reason no surface had to learn a sixth status;
* the sub-counts sum to `failed`.

The *wording* is one vocabulary too (`state.TASK_STATUS_LABELS` /
`format_task_status`): `1 failed (validation-exhausted)` in a tally, `failed
(validation-exhausted)` on the task itself. A summary renders the kinds
*instead of* a plain `2 failed` whenever they are known, so one failed task is
never counted twice in the same sentence; plain `failed` remains the fallback
for a counts dict carrying no sub-counts (a pre-v0.7 engine's `GET /status`),
and it is a *trouble* flag under both meanings — `ralphctl runs`' `⚠` and the
hub's TASKS cell mark a plan that gave up, not just one mid-flight. The
per-task half of the same answer is `state.task_failure_kinds()`, published as
`taskFailureKinds` by every surface that serves the plan itself (`GET /tasks`,
`ralphctl tasks --json`, the hub's run-detail payload) so no renderer
re-implements the migration rule — `app.js` included.

**Reading it: unknown is not zero.** The engine is this file's only writer
(`RunDir.write_tasks`): it atomically replaces the authoritative record
(§5.1.1) and then this view, and its own reads use only the record. A view
edited by hand changes nothing the engine reads — the next plan write emits
`plan.external_edit_refused` and restores the view (§5.4); `ralphctl steer` and
`ralphctl amend --reopen` are the supported ways to change a plan. A view can
still fail to parse (a run dir from before the engine owned the plan, when the
agent rewrote it in place; a hand edit caught half saved; a damaged disk), and
a reader that catches `JSONDecodeError` and falls back to a default then
reports `0/0 tasks` for a run with a full plan — a lie no writer can rule out
for every reader, so it is fixed in the read path. So there is exactly one read path, `state.read_tasks_doc()`, returning
a `TasksRead` whose `source` distinguishes the four cases that used to collapse
into one:

| `tasksSource` | means | `tasksStale` |
|---|---|---|
| `absent` | no `tasks.json` yet — an empty plan really is the truth | `false` |
| `file` | parsed straight off disk, empty plan included | `false` |
| `last-good` | it would not parse; this is the last payload that did | `true` |
| `unreadable` | it would not parse and nothing ever did — ignorance, not an empty plan | `true` |

A parse failure is re-read a bounded number of times first
(`TASKS_READ_ATTEMPTS` attempts `TASKS_READ_DELAY` apart, ~30ms worst case),
which outlasts a brief write window and is shorter than any request budget.
The last-good payload is held in memory and mirrored to
`<run-dir>/.tasks-last-good.json` **only at the moment a read actually fails**,
never on the happy path: the file exists so the fallback survives an engine
restart, not as a second copy of the plan that could drift from `tasks.json` or
be mistaken for it. A read-only viewer of somebody else's run dir passes
`persist=False` and writes nothing at all.

`TasksRead.contract` — `{tasksStale, tasksSource}` — travels with every payload
that carries such a read: `GET /tasks`, `GET /status` (as siblings of the `tasks`
counts, never keys inside them, which summarisers iterate as statuses), the hub's
run payloads, `ralphctl tasks --json`. `tasksStale` is always present, so its
absence means "an older engine wrote this" and never "fresh", and
`TasksRead.notice` words the condition once for every surface. Progress cells are
rendered from the same read too (`TasksRead.row_fields`: raw counts plus
`tasksDisplay`/`tasksSummary`/`tasksTrouble`/`tasksColumn`), which is how
`ralphctl runs`' and the hub's `TASKS` columns cannot disagree — and why a
plan-less run shows an empty cell rather than `0/0`.

### 5.4 events.jsonl

Append-only, one JSON object per line, `id` monotonically increasing from 1 and
`ts` in UTC. `RunDir.emit()` assigns the id under a lock and scrubs known secret
values out of the line before it touches disk. The file is never rewritten or
rotated and ids continue across resumes, so a follower can replay from id 0 and
reconstruct the whole run, including its restarts.

The three `phase_gate.*` events (PRD v0.37 requirement F.1, #313) each carry `planPhase` (the phase id, the same key `status.json` carries as an object, §5.2), `approach` and `round`; `phase_gate.rejected` also carries `blockingFindings`, the blocking-finding count of the rejected verdict. They are the gate's whole move list: `due` (the review was dispatched), `passed` (the gate opened), `rejected` (the cure rung was taken).

| type | fields | emitted when |
|---|---|---|
| `state` | `state`, `resumed` | the loop enters `running` (with `resumed`), and once with the terminal state |
| `run.fault` | `faultClass`, `reason`, `path` | v0.41 requirement H.3: the protected task record could not be written even after one repair and retry; `faultClass` is `"record_write"`. The `state` event that follows is `aborted`, and `status.json` carries the same `faultClass` and `reason`; `ralphctl resume` continues the run |
| `siblings.reaped` | `state`, `count`, `errors` (and `error` when the listing failed) | v0.38 requirement E.1 (#319): the run reached a terminal state (`succeeded`, `failed`, `aborted`, `exhausted`) with docker access and the engine removed the containers labelled `ralphd.run=<run>` and `ralphd.role=sibling`; `count` is how many were removed, `errors` maps each container id it could not remove to the reason. Never emitted by a run without docker access |
| `phase` | `phase`, `approach` | a `planning`/`worker`/`review` phase starts; `reflect` carries no approach |
| `planning.warning` | `approach`, `warning` | v0.23 requirement F.1 (#222, task 022): the accepted-proposal path (`_step_planning`) surfaces one entry of `plan_ingestion.PlanIngestionResult.warnings` -- until this task accumulated but never read by anything at runtime, so `normalize_task_tiers`' degenerate-all-`hard`-tier warning and `normalize_task_estimated_iterations`' defaulted-estimate warning were invisible outside a unit test. One `log` event (`level: "warning"`) plus one of this event per warning string; a proposal that produces no warning emits neither |
| `iteration.start` | `number`, `phase`, `model` | an iteration's agent process is about to start |
| `iteration.attempt_archived` | `number`, `attempt`, `path`, `files` | a reused slot's earlier (crashed) attempt was moved to `iterations/NNNN/attempts/NN/` before the new one wrote (§5.5) |
| `iteration.end` | `number`, `phase`, `exitCode`, `interrupted`, `sawComplete`, `sawVerified`, `error`, `faultClass` | that iteration finished |
| `task` | `taskId`, `oldStatus`, `newStatus`, `tsEpoch` (v0.42, additive: the same instant as `ts` in sub-second epoch seconds, absent in older run dirs), `approach` (v0.42, additive: the approach that recorded the move, absent in older run dirs) | a task's status changed in `tasks.json` (polled while the agent runs, so it lands mid-iteration) |
| `signal` | `signal` (`COMPLETE` \| `VERIFIED` \| `taskVerified`), `taskId` | a sentinel was accepted |
| `progress_claim` | `taskId`, `corroborated`, `deltaSize` | a worker's `progress` block (§4.5) was accepted alongside `no_verdict` -- `corroborated` iff `commit`/`file` evidence lined up with a nonzero workspace-fingerprint delta, or `external` evidence was the first of a consecutive run of tree-delta-free claims on that task; `deltaSize` is `_progress_claim_delta_size()`'s own count of changed paths (task 012, PRD requirement A.2, #156) |
| `task.repoll_backoff` | `taskId`, `consecutiveCount`, `backoffSeconds`, `deferredUntil` | the SECOND or later consecutive re-poll on this task (PRD v0.29 requirement A.1-A.4, #279, task 001; §4.5's re-poll definition) -- `LoopSupervisor._apply_engine_repoll_backoff` deferred the task back to `pending` instead of letting the ordinary no-progress witness formula see this pass; `consecutiveCount` is the ladder position (`2`, `3`, `4`, ...), `backoffSeconds` is `min(600 * 2 ** (consecutiveCount - 2), 1800)` |
| `deferred_wait` | `taskId`, `until`, `deadlineAt`, `boundedBy` (`"until"` \| `"poll"` \| `"deadlineAt"` \| `"steering"` \| `"abort"` \| `"undefer"`), `sleptUntil`, `waitedS` | nothing is runnable and at least one `pending` task carries `deferredUntil` (§4.5's `"deferred"` verdict, task 021) -- the engine sleeps until the earliest `deferredUntil` (or, for a condition deferral, its next poll, `"poll"`), bounded by the job's own `deadlineAt`; `boundedBy` names what actually ended the sleep (`"undefer"` when an operator's `POST /tasks/{task_id}/undefer` release cut it short) (v0.20 requirement C.1, #156, task 022) |
| `task.deferred_until_tasks` | `task`, `ids`, `round`, `proposed`, `reason` | a worker's `verdict: "deferred"` carrying `untilTasks` (#335) was applied in one `tasks.json` write: the report's `proposed_tasks` were inserted (`proposed` lists their ids), `ids` were added to the task's `dependsOn`, and the task went back to `pending` with `deferredReason`, `deferredBehind` (the ids), `deferralRounds` (`round`, the task's own count) and, once every id satisfies a dependency, `deferredBehindSatisfiedAt` (when they first did). It spends no progress budget, raises no tier, runs no verify and adds no strike; the approach's no-progress count is left exactly where it stood (neither raised nor reset). A task whose progress budget is spent owes a forced split, so the forced split gate refuses its deferral behind tasks through the contract ladder and nothing is written |
| `task.deferral_released` | `taskId`, `releasedBy` (`"tasks"` \| `"condition"` \| `"timeout"` \| `"operator"`), `ids` (with `"tasks"`) | a deferral ended and the loop cleared its record before the next selection. `"tasks"`: every id an `untilTasks` deferral waits behind satisfies a dependency (`completed`/`validated`/`superseded`/a settled petition; `deferralRounds` stays, it is the cap's counter). `"condition"`: an `until.cmd` poll exited 0 (#329). `"timeout"`: `max` or `deferredUntil` passed first. `"operator"`: `POST /tasks/{task_id}/undefer`. When a deferral has several ways out the first one actually met wins (§4.5): each counts from the moment it became true, so only one release is committed and recorded, whichever order the loop observes them in. A time-only deferral (a plain `deferredUntil`) is released as on 0.40, with a log line and no `task.deferral_released`. When a deferral was behind tasks too, an early release also drops the `dependsOn` edges it added |
| `task.deferral_poll` | `taskId`, `pollCount`, `at`, `exitCode` (`null` when killed), `timedOut`, `outputTail` | one `until.cmd` poll ran (#329); `at` is its slot on the `pollStartedAt + k * pollEvery` grid and `outputTail` is the last 2 KB of its output with known secrets redacted |
| `task.deferral_condition_met` | `taskId`, `exitCode` (`0`), `outputTail`, `pollCount` | the poll exited 0 and released the task; `outputTail` is at most 2 KB, redacted |
| `task.deferral_timed_out` | `taskId`, `lastExitCode`, `outputTail`, `pollCount`, `deadlineAt` | the condition never came true before `deadlineAt`; the task is released and its record keeps `deferralTimedOut` for its next prompt; `outputTail` is the last poll's, at most 2 KB, redacted |
| `task.deferral_refused` | `taskId`, `rounds`, `cap` | the task had already deferred behind tasks `defer_behind_tasks_cap` times (job config, default `3`); the report went back through the contract ladder and the refusal is recorded in `status.json`'s `lastRefusedWorkerSplit` for the worker's next prompt. The task is on ordinary progress accounting |
| `task.undeferred` | `taskId`, `until`, `reason`, `by` (`"operator"`) | the loop applied an operator's `POST /tasks/{task_id}/undefer`: the task's `deferredUntil`/`deferredReason` were cleared (`until`/`reason` are the cleared values) before the next task selection; a release whose task was no longer deferred emits nothing and writes nothing. `state.task_transition_history` renders it as an operator cut (`kind: "undeferred"`, cause `operator: undeferred (...)`), distinct from a deferral expiring |
| `steering.received` | `file` | a steering message was stored |
| `steering.consumed` | `file`, `iteration` | an actionable phase finished cleanly with it (§4.6) |
| `infra_wait` | the whole `infraWait` payload plus `backoffS` | a backoff wait starts |
| `infra_retry` | `phase`, `attempt`, `maxAttempts`, `error`, `noTrafficTimeout`, `instantFailure`, `backoffS`, `waitedS`, `budgetS`; a judge fault also carries `judgeFault: true` | an attempt classified as an infra fault, including a judge fault that outlived `judge_retry_max` retries (v0.36 F.3; `backoffS` is `null` once the outage budget is spent) |
| `infra_retry_now` | `phase`, `attempt`, `error`, `source`, `message`; for a rate-limit wait `phase`, `rateLimitWait`, `source`, `message` | the operator woke a backoff wait or a rate-limit wait |
| `rate_limit_wait_started` | `phase`, `rateLimitType`, `resetsAt`, `since`, `waitS`, `resetsKnown`, `reason` (`"rate_limit"` \| `"preempt"`); a preempt also carries `utilization` | a rate-limit wait starts (§8.4); the notifier is told |
| `rate_limit_wait_ended` | `phase`, `rateLimitType`, `waitedS`, `wokenBy` (`"reset"` \| `"retry"` \| `"abort"`), `reason` | the rate-limit wait ended; the notifier is told |
| `rate_limit_ceiling_reached` | `phase`, `rateLimitType`, `resetsAt`, `waitedS`, `maxWaitS`, `plannedS`, `reason` (`"rate_limit"` \| `"preempt"`) | a rate-limit wait would pass `rate_limit_max_wait_s`, so it did not start (§8.4); the run ends `failed` with the rate-limit-ceiling `ending` (§5.2's identifier table) and the notifier is told |
| the provider-refusal event (its name, the same token as the refusal `ending`, is spelled in §5.2's identifier table) | `phase`, `iteration`, `family`, `description`, `match`, `httpStatus`, `errorType`, `harness`, `message` (scrubbed) | an iteration was classified `refused` (§8.4); the run ends `failed` with the refusal `ending` and the notifier is told |
| `infra_recovered` | `health`, `infraWaitTotalS` | an iteration reached the model again |
| `run.paused` | `reason` | optional; the run is held: `operator` for a `POST /pause` that takes effect, else (an `awaiting_input` park) the engine's `pauseReason` persisted to `status.json` |
| `run.unpaused` | `pausedS` | optional; the run's pause ended, `pausedS` seconds after the first `run.paused` of the stretch |
| `deadline_extended` | `phase`, `attempt`, `waitedS`, `infraWaitTotalS`, `deadlineAt`, `reason`; a rate-limit wait carries `rateLimitWaitTotalS` instead of `attempt`/`infraWaitTotalS` and `reason` `"rate limit wait"` | a finished wait pushed the deadline out |
| `reflect_infra_delay` | `phase`, `delayS`, `error`, `budgetS` | reflect waits before its first attempt because the job just died on an infra fault |
| `reflect_done` | `ok`, `error` | the reflect phase's verdict |
| `reflect_tombstone_cleared` | `path` | a successful reflect attempt removed a stale `reflection/FAILED.md` left by an earlier one (§12.2) |
| `reflect_skipped` | `attempted`, `signal`, `reason` | a signal was taking the engine down, or a spend cap on `reflect` or `total` refused the reflection (`attempted: false`) or interrupted it mid-attempt (`attempted: true`; `signal` is null in both; §4.5), so the reflect phase rendered no verdict (§8.4) |
| `spend.warning` | `hat`, `level`, `approach`, `cap`, `spend`, `threshold`, `source`, `kind` (provider caps only: `provider`) | v0.39 (#321): a cap's spend first reached 80 % of it (`threshold` is `0.8`), once per overall cap and once per approach for a per-approach cap (§4.5). `hat` is the capped key (a hat, a provider or `total`), `level` is `overall` or `per_approach`, `approach` the approach it was reached in. The engine POSTs the same fact to the configured notifier (a `notification.sent`/`notification.failed` event follows). Emitted only on a run with `spend_caps` |
| `budget.warning` | `budget`, and `used`, `limit` (`iterations`) or `deadlineAt`, `remainingS` (`deadline`) | written at an iteration boundary, before the next iteration is counted and before its `iteration.start`. `iterations`: `used`, the iterations counted against the budget (every refund subtracted), is at least 80 % of `limit`. `deadline`: the seconds left to the current deadline (`deadlineAt`, extensions included; `remainingS`, never below 0) are at most 20 % of the time from this launch's start to that deadline. Once per crossing: status.json `budgetWarned` names the budgets warned about, a budget that is no longer near at a later boundary leaves it and can warn again. Needs no notifier and changes no decision |
| `plan_review.rejected` | `approach`, `revisionsUsed`, `settled` | the peer plan reviewer objected, or named no usable verdict, and the engine acted on it. `settled: false`: the planner gets another revision, and `revisionsUsed` counts that one. `settled: true`: the plan goes ahead regardless (the revision bound is reached, or the revision is refused over recorded work), and `revisionsUsed` is the number already used. An approval, and the re-ask of an interrupted reviewer, write none |
| `spend.exhausted` | `hat`, `level`, `cap`, `spend`, `action`, `refusedHat`, `source`, `kind` (provider caps only: `provider`) | v0.39 (#321): a hat was about to be dispatched past a spent spend cap and was not. `hat` is the capped key (a hat, a provider or `total`), `level` is `overall` or `per_approach`, `action` is `replan` (a per-approach cap on a non-last approach, from any step), or `exhausted`, whichever hat was refused, the post-terminal `reflect` included (§4.5). Emitted only on a run with `spend_caps`; the engine also POSTs it to the configured notifier |
| `spend.unpriced` | `hat`, `model`, `rate`, `counted`, `number`, `kind`, `provider` (the last two when the model's provider carries a cap: `kind: provider`) | v0.39 (#321): an iteration on a capped hat (v0.40: or on a capped provider, whose overall and per-approach counters take `counted`) came back unpriced and was counted at the highest rate the pricing chain knows for the model's family (`rate`, USD per million tokens per counter), `counted` dollars (§4.5) |
| `spend.interrupted` | `hat`, `level`, `cap`, `spend`, `overshoot`, `source`, `iterationHat`, `kind` (provider caps only: `provider`) | v0.39 (#321): a live iteration's running cost plus the capped key's own prior spend (the hat's counter for a hat cap, the provider's counter for a provider cap, the run total for `total`) reached a spend cap and the runner ended the iteration through the `iteration_timeout_s` kill path (§4.5). `hat` is the capped key (a hat, a provider or `total`), `level` is `overall` or `per_approach`, `spend` is the figure at the crossing, `overshoot` is `spend - cap`, `iterationHat` the hat that was running. Emitted only on a run with `spend_caps`; the next dispatch check then applies B.2 |
| `budget_changed` | `field`, `previous`, `iterations`\|`maxApproaches`\|`iterationTimeoutS`\|`jobDeadlineEpochS`\|`curePassCeiling`\|`rateLimitMaxWaitS`\|`spendCaps`, `delta`, `iterationsUsed` (`iterations` field only), `source` | a live-engine budget knob was changed in flight via `PATCH /config/budget` -- task 003/#94 (a) widens `field` past `iterations` alone, task 010 (v0.27 requirement C.3) adds `curePassCeiling`, `rateLimitMaxWaitS` is the rate-limit wait ceiling (§8.4), and `spendCaps` (v0.39, #321; carries `previous` and `spendCaps`, the caps before and after, and no `delta`) is a `budget --spend`/`--spend-approach` change |
| `log` | `level`, `message` | anything the loop wants an operator to see: a no-progress approach, batching violations, instant-failure streaks, abort diagnostics |
| `operator_escalation` | `approach`, `reason` (the escalating park's own key -- review's, the gate's or a plan phase gate's `phase_gate_operator_input_needed`, which also carries `planPhase`, §5.2's identifier table; all carry `replanAvailable`), `escalation`, and -- v0.23 requirement A.7 (#224, task 017; cure task cure-01-04, F04, widens the scope below) -- six more fields on EVERY review ladder park (an `awaiting_input` park, whichever trigger held it; a pause handed no `cure_preview` builds these off `LoopSupervisor._effective_cure_preview`'s own fresh `state.cure_pass_preview` walk over the current tasks and its blocking findings) -- never on any other park in this list: `taskIdsValidatedToPending` (`state.cure_pass_preview`'s own `reopenedTaskIds`, `[]` when nothing would be reopened), `insertCount` (that same preview's `insertCount`, still counted even when nothing would be reopened), `costSpentThisApproach`/`tokensSpentThisApproach` (`usage.byApproach[str(approach)]`'s own `state.format_cost` text and `totalTokens`, both possibly `null` for an approach with no usage yet), `approachOfMax` (`"approach <n> of <N>"`), and `hubLink` -- `JobConfig.hub_base_url` (optional, `RALPHD_HUB_BASE_URL` or a job.yaml `hub_base_url:` key, unconfigured by default, same shape as `notifier_url`) joined with `"/#/run/<runId>"` when configured, else the hub's own default loopback host with no port (`"http://127.0.0.1/#/run/<runId>"` -- the engine has no channel to learn the port `ralphctl ui --port` chose), never the bare relative fragment F04 named as not actionable from a phone notification. Task 007 (v0.26, #269) adds a SEVENTH field to that same widened set, `nextStepIfUnanswered` -- `"cure_pass"` \| `"archive_and_replan"` \| `"finishing"` (cure task cure-01-05, PRD v0.27 requirement C.4, DoD 3, adds the third value), `LoopSupervisor._review_cure_pass_available(approach)`'s own fresh, read-only verdict at the moment of pausing (never inferred from `taskIdsValidatedToPending`/`insertCount` above -- a reviewer-requested gate can be curable while reopening nothing), refined by `replan_available`/`approach < cfg.max_approaches` when no cure pass is available -- `"archive_and_replan"` when a fresh approach is still budgeted, `"finishing"` when this pause fires on the run's own LAST approach, since the archive/replan-or-finish tail (`_step_review`/`_step_verdict_gate`) then ends the run instead of starting a new one -- so the hub's own `parkedQuestion.consequence` (below) can name which of the three an unanswered pause is about to take without re-deriving it. Task 011 (v0.27 requirement C.4, #275), extended by cure task cure-01-05 and widened once more by task 003 (this wave): the six-item preview itself now names the edge `nextStepIfUnanswered` names, not the raw findings' own reopen prediction, whenever those two disagree -- exactly when `LoopSupervisor._review_cure_pass_available` says no, whatever the reason: the approach's own cure-round allowance already spent (`LoopSupervisor._cure_pass_ceiling_spent`; a same-set or superset rejection is not a reason on its own, since with rounds left it spends a round and cures, v0.36 requirement C.2), OR the findings were never curable at all (a mixed set, an all-incurable set, a criteria-tamper finding) -- reads `taskIdsValidatedToPending: []`/`insertCount: 0` here, never the real reopen/insert numbers a cure pass over the identical findings would have produced (task 003: before this task, a mixed/all-incurable set's own preview still read its "honest partial" `state.cure_pass_preview` reopen/insert count computed off the findings themselves -- one slot per finding whether or not that finding was itself curable -- even though no cure pass ever ran over it either; `_review_cure_pass_available` alone, not a narrower "was this structurally curable" gate first, is what this task's zeroing now keys off). The `escalation` text names the live lever that would change the outcome (`ralphctl budget <run> --cure-passes +N|N`, v0.27 requirement C.3, task 010) ONLY when the spent allowance is that actual cause -- never for a mixed/all-incurable set, which raising the allowance cannot fix. The delivered notification digest (`LoopSupervisor._operator_escalation_digest_text`) carries that note on exactly the same condition as the `escalation` text, and the note contrasts the cure edge with the edge an unanswered pause takes -- archive-and-replan while an approach is left, finishing the run on the last one. A park whose trigger is `cure_rounds_spent` names it too, on both surfaces, when the approach's cure-round allowance is what refuses its all-curable rejection a cure pass. The gate's park now carries this SAME six-item payload too (before task 011 it carried none): the gate's own C.1 park fires ONLY when the current approach's shared cure-round allowance is spent (task 002, this wave: for every blocking-set shape, not only the all-curable one), so its preview is always the zeroed `taskIdsValidatedToPending: []`/`insertCount: 0`; its text and its delivered notification digest both name `--cure-passes` only for an all-curable rejection (raising the ceiling cannot cure a mixed/all-incurable one, so that note is never appended to either surface for it) -- but (cure-01-05) `nextStepIfUnanswered` still reads `"finishing"`, never `"archive_and_replan"`, on this pause's own last approach, and (task 002) for ANY mixed/all-incurable rejection whatever approaches remain. The rendered `escalation` text for every one of these pauses also names each blocking finding's own `cured_when` verbatim, beside its `clause`/`evidence` (cure task cure-01-04, F04) | the engine paused or parked itself (§4.6): a rejection ladder park (§4.2), or one of the non-findings holds below; `reason` tells them apart. A no-progress approach, dependency-graph faults and a broken review channel raise no escalation (v0.36 requirements F, §4.2). v0.36 requirement B: review's park key names review's rejection-ladder park (§4.2, state `awaiting_input`) -- a rejection whose unwaived blocking findings include a `curable: false` one, that the reviewer escalated with `raise_operator_gate`, or that arrives with the approach's cure rounds spent holds, ON by default (`JobConfig.operator_input_needed_pause`), with `replanAvailable` recording whether an unanswered park would replan or end the approach budget. v0.27 requirement C.1 (task 008) adds the gate's park key: the peer verdict gate's park by the same ladder, for every blocking-set shape -- all-curable, mixed and all-incurable alike -- when a blocking finding is `curable: false` or the approach's `cure_pass_ceiling` allowance is spent. The 0.35 discretionary gate, repeated-signature park and per-ruling re-park are gone: nothing else raises this event for a rejection. Task 001 (PRD requirement A, #269): for review's park, this event's own `escalation` field always keeps the FULL text above, unedited; the notification actually POSTED for either park reason is a separate, bounded DIGEST (§4.6) that never carries a finding's evidence. Task 002 (#269 follow-on): each finding's own `resolve with:` `ralphctl amend` invocation -- present on the FULL text of every pause reason in this list, never only the two the digest above covers -- now names the finding by id (`F<n>`, matching the `Finding <n> (...)` header immediately above it) plus its own `clause`, instead of repeating that finding's `evidence` a second time inside the `--waive` argument; the evidence still appears exactly once, on the finding's own `evidence:` line, never inside the resolve command too |
| `input.parked` | `kind`, `trigger`, `judge`, `findings`, `cureRoundsUsed`, `cureRoundsAllowed`, `approach`, `maxApproaches`, `expiresAt`, `onTimeout`, and `planPhase` on a phase gate's park (the `inputQuestion` fields, §5.2 -- `parkedAt` is the event's own `ts`) | v0.36 requirement C.1/H.2: the run entered `awaiting_input` on a findings question (§4.1), or (v0.38 A.5, B.2/B.3) on a `petition_hold` or `verified_unchanged` question. Emitted once per park, at the park site, after `status.json` already reads `state: "awaiting_input"`. A findings park emits it after the `operator_escalation` event that carries the full escalation text. A `petition_hold` or `verified_unchanged` park emits NO `operator_escalation` event: its order is the `status.json` write, `run.paused` (`reason` is the park kind), `input.parked`, a `log` event, then one notification attempt (§12.3a); its payload is the whole `inputQuestion` except `parkedAt` -- the findings fields with `findings: []`, `judge` `null` or `review`/`verdict_gate`, `expiresAt: null`, `onTimeout: never`, plus `heldTasks`, `text` and (`verified_unchanged`) `reviewStateKey`, and never `planPhase` or `timeoutAtPark` |
| `input.answered` | `outcome` (`"verified"` \| `"cure"` \| `"next_approach"`), `judge`, `approach`, `waived` / `accepted` (finding ids), `cureRounds`, `approachesGranted`, `waiverFiles`, `rulingFile`, and `planPhase` when the question was a phase gate's, and `trigger: "last_cure_pass"` when the question was that park's (v0.43 A.8) | v0.36 requirement C: `LoopSupervisor.answer` accepted an answer to an `awaiting_input` findings question (`ralphctl answer`, the hub panel or `POST /answer`). Emitted once, after the waivers and the note's ruling were written and `inputAnswer` was persisted, just before the park is released. A `petition_hold` park's answer emits `outcome: "petition_hold_released"`, `kind`, `approach` and `heldTaskIds` only; a `verified_unchanged` park's emits `outcome: "verified_unchanged_released"`, `kind` and `approach` only (a `secret` park's: `outcome: "secret_handled"`, `kind`, `approach`, `baseSha`). Those answers write no waiver and no `inputAnswer`, and carry no `judge`, `waived`, `accepted`, `cureRounds`, `approachesGranted` or `waiverFiles`; they carry `rulingFile` only when the answer's note was recorded as a ruling (v0.42 B.5): the event is emitted, then `resume()` clears the park (`run.unpaused`) |
| `task.verify_rejected` | `taskId`, `attempt`, `reason` | v0.41 B: a verify rejection of a task was recorded (one per rejection; the task record keeps only the latest `validationNotes`); the resolver's prompt lists every one |
| `dead_end.detected` | `kind`, `taskIds`, `approach`, and `blockedTaskIds` / `deadTaskIds` (`unreachable`) or `faultKind` (`no_selectable`) | v0.41 A: the engine detected one of the four dead-end kinds (§4.6); status.json `deadEnd` is set in the same step |
| `verdict_gate.no_verdict` | `hat`, `approach`, `reason` (`"output_truncated"` \| `"empty_reply"`, `"unparseable_reply"`, `"judge_crashed"` or `"judge_timed_out"` for a phase-scoped peer gate, §4.2), `parked` (always `false` since v0.36 F.3), and `outcome` (`"retry"` \| `"spent"` \| `"abort"`) unless no budget remained | the peer verdict gate had no verdict after every retry (§8.4); the fault is an infra fault under the outage budget: `outcome` says whether the gate is asked again after a backoff or the spent budget ends the run `unreviewed`; with no budget left the run ends `unreviewed` at once and `outcome` is absent |
| `review.no_verdict` | `hat`, `approach`, `reason` (`"output_truncated"` \| `"empty_reply"`, or `"unreadable_verdict"` \| `"unusable_findings"` \| `"judge_crashed"` \| `"judge_timed_out"` for a phase review, §4.2), `parked` (always `false` since v0.36 F.3), and `outcome` unless no budget remained | the review hat had no verdict after every retry (§8.4); the same outage-budget route as `verdict_gate.no_verdict`. Nothing is recorded for the approach: no `approach.verdict_recorded` is emitted |
| `review.contract_fault` | `guard` (the unreadable-verdict or the unusable-findings guard, both spelled in §5.2's identifier table), `approach`, `errors` (at most three validation errors) | review's contract ladder was exhausted over an unreadable verdict claim or an unusable findings channel (v0.36 F.3, §4.2); an `infra_retry` (`judgeFault: true`) follows, and review is asked again after the backoff or the spent budget ends the run `failed`, `unreviewed` |
| `review.retry` | `hat`, `attempt`, `cap`, `reason` (`"output_truncated"` \| `"empty_reply"`, review's also its two contract-fault reasons (spelled in §5.2's identifier table), and in a phase review's scope `"judge_crashed"` \| `"judge_timed_out"`, §4.2) | the review hat's reply was cut off by the provider (`stopReason: length`, no text), was empty after the whole contract ladder, was non-empty but left unreadable by the ladder (the two contract-fault reasons), or -- in a phase review's scope -- the engine cut the iteration short by a crash (an abnormal exit, a death by signal included) or its own timeout (`judge_crashed` / `judge_timed_out`, no ladder run: there is no reply to repair); the engine re-dispatches review as a fresh, uncharged iteration through the same retry helper as `verdict_gate.retry`; `attempt` counts from 1, `cap` is `judge_retry_max` (§8.2), so the retries stay bounded and a crash or timeout that outlives them is `review.no_verdict` (an infra fault, never a rejection) |
| `verdict_gate.retry` | `hat`, `attempt`, `cap`, `reason` (`"output_truncated"` \| `"empty_reply"`, and for a phase-scoped peer gate `"judge_crashed"` \| `"judge_timed_out"`, §4.2) | the peer verdict gate's reply was cut off by the provider or empty after the contract ladder, or -- for a phase-scoped peer gate -- the engine cut the iteration short by a crash (an abnormal exit, a death by signal included) or its own timeout; the engine re-dispatches the same hat as a fresh, uncharged iteration; `attempt` counts from 1, `cap` is `judge_retry_max` (§8.2), so the retries stay bounded and a crash or timeout that outlives them is `verdict_gate.no_verdict` (an infra fault, never a rejection) |
| `operator_ruling_honoured` | `approach`, `signature`, `rulingSeq`, `rulingFile`, `verdict` (review's own raw `verdict` string for this pass) | v0.23 requirement A.4 (#224, task 015): once review's `awaiting_input` park (above) has held a rejection and review is re-asked over the SAME approach, a LEGIBLE fresh verdict (never on a pass whose review contract faulted, which never rendered one) that lands over a signature a recorded operator ruling (task 013's `ralphctl rule`/`POST /rule`/hub textarea, `LoopSupervisor._ruling_honoured_for_approach`) answers is named here — the auditable trace of which ruling review actually honoured, whatever the fresh verdict turned out to be. Plain equality on the same content-derived signature `_repeated_rejection_signature` already compares; the ruling's own TEXT is never read, parsed or classified to decide this |
| `repair` | `action`, plus the names/ids involved | appended host-side by `ralphctl repair`, which records only names, never values |
| `workspace_version_mismatch` | `workspaceVersion`, `engineVersion` | v0.20.1 requirement E.3 (#190/#191, task 017): emitted once per process start, from `LoopSupervisor.__init__`, when the workspace's own recorded `__version__` (`src/ralphd/__init__.py` under the workspace, read as text, never imported) differs from the running engine's -- alerted through the same `self.notifier` path an `operator_escalation` pause already uses (D.1/E.5), never a second channel. Silent (no event, no alert) when the workspace's version literal is unreadable/absent or matches exactly |
| `notification.escalation_undelivered` | `reason` (the escalating pause's own `reason` string, same vocabulary as `operator_escalation` above) | v0.26 requirement A.4 (task 004, #269): an operator-escalation notification (never a `petition_hold` or `verified_unchanged` park's single best-effort one) never reached the notifier after `LoopSupervisor._ESCALATION_DELIVERY_MAX_ATTEMPTS` (3) delivery attempts with bounded backoff between them (§4.6). Each attempt still emits its own honest `notification.sent`/`notification.failed` event (task 009, requirement B.1, #197, unchanged); this is the ADDITIONAL, distinct signal that the escalation itself was never delivered at all, so a reader watching only `notification.failed` cannot mistake a transient blip for a pause nobody was ever told about |
| `diff_range.unknown` | `workspace`, `message` | PRD v0.42 A.3 (warning level): a confirmation review or phase review was built over a workspace in which no git checkout resolved a head, so its `### Diff range` says the range is unknown rather than printing `None..None`. `workspace` names the workspace |
| `git.timeout` | `level`, `subcommand`, `command`, `timeoutS`, `ref` | PRD v0.42 C.4 (warning level): A git read the engine takes (the task-boundary commit scan, the head, diff and fingerprint readers of the progress witness, the clean-tree check) outlived its bound (`timeoutS`: 30 s for the commit scan and the changed-paths diff, 10 s for `rev-parse HEAD`, `ls-files` and `status --porcelain`) and failed open exactly as an unavailable `git` does: `level: "warning"`, `subcommand` (the git subcommand), `command` (`["git", <subcommand>, <its arguments>]` -- the engine's own `-C <workspace>` and `-c safe.directory=` prefixes are not included -- with every URL's userinfo replaced by `***` and every known secret value masked, so a credential-bearing `workspace_push_remote` is never recorded), `timeoutS`, and `ref` (the sha or `base..head` range when the read was about one, else `null`). One event per timed-out read; the run carries on |
| `phase_gate.due` | `planPhase`, `approach`, `round`, `startHead`, `edge` (only when a `worker -> review` edge sent the exit here, §4.2) | PRD v0.37 requirement B.5/C.1 (#313): a phase before the last became due and its phase review is dispatched; the phase's gate reads `reviewing` from this event until the verdict is applied. Never emitted for the last phase or on a plan without phases |
| `phase_gate.rejected` | `planPhase`, `approach`, `round`, `judge` (`review` or `verdict_gate`), `blockingFindings` (the blocking-finding count), `taskIds` (the cure tasks inserted), `edge` (only when a `worker -> review` edge sent the exit here) | PRD v0.37 requirement D.4 (#313): a phase review or phase peer rejection took the cure rung -- cure tasks were inserted in that phase, `phases[].rounds` went up by one, one round was counted against the approach, and the gate stays `closed`. A rejection that parks, exhausts the budget or reaches no verdict is not this event |
| `phase_gate.passed` | `planPhase`, `approach`, `round`, `records`, `nextPhase` | PRD v0.37 requirement C.4 (#313): a `verified` phase review (and, with `peer_verdict_gate` on, a peer approval) set the gate `passed`; `records` are the `artifacts/phase-reviews/` paths just written (the review's two, plus the peer's two) and `nextPhase` is the phase that is now the open one. Never emitted for the last phase |
| `approach.cure_pass` | `approach`, `curePasses`, `taskIds`, `findings`, `blockingBefore`, `blockingAfter`, `passNumber` | a `rejected` review whose blocking findings are all curable took the cure-pass edge (v0.18 requirement C.1, #141) rather than an ordinary replan -- `taskIds` is `state.insert_cure_tasks`'s own return value verbatim: the appended cure tasks, plus (v0.20 requirement E.3, #167, task 032) one re-take task id per `invalidates` path with no existing record task and no re-take task already appended for that path in this approach (#209 defect 3: a path that already has one names that SAME id again, re-opened at the new cure's tree, never a duplicate row), plus the ids of any lane-verification/lane-record task pair `insert_cure_tasks` re-opened instead (a path that IS the plan's own final lane-evidence record -- and, since the same defect, a task the engine itself authored, `origin: "review-cure"`, is never recognised as that record nor as its verification step, so a later pass no longer re-opens an earlier pass's landed cure task; #209 defect 3's RESIDUAL makes it not always a pair -- a lane-record id can be named with NO verification id beside it, when every one of that record's own evidence steps is declared `tasks[].orderingOnly`, and then the cure task joins the RECORD's `dependsOn` rather than a verification step's while the declared step keeps its terminal status and is not named at all) -- `findings` the blocking findings they were appended for, `curePasses`/`passNumber` are the same new per-approach count (`passNumber` added by v0.20 requirement E.1, #167, task 030, naming which of the approach's own cure rounds this is — bounded by `JobConfig.cure_pass_ceiling`, job.yaml key `cure_pass_ceiling`, default 3, plus the approach's `cureRoundTopUps` entry, one count both cure channels draw on since v0.36 requirement C.2 (a run-wide budget across both channels from v0.21 requirement A.2, #192, task 002, the module-level `CURE_PASS_CEILING` (3) literal before it)), and `blockingBefore`/`blockingAfter` (also task 030) are the blocking clause sets (sorted, by `clause`) the immediately preceding granted pass recorded and this pass itself recorded -- `blockingBefore` is `[]` on an approach's first pass. **Since v0.23 requirement B.4 (task 008, #221), this snapshot is no longer everything this pass put into motion, permanently**: a record/verification pair named here because the walk re-opened it on the finding's `invalidates` prediction can be un-reopened AFTER this event was written, once every cure task that shared its `preCureHeads` baseline reaches `completed`/`validated` and their combined diff never touches the record's cited path (`task.un_reopened`, `source: "cure-reconciliation"`) -- so a reader reconstructing "what is still pending because of this pass" from `taskIds` alone, without also reading the later event stream for a matching `task.un_reopened`, can overcount |
| `task.criteria_repaired` | `taskId`, `oldCriteria`, `newCriteria`, `lints`, `source` (`"plan-ingestion"` \| `"cure-insertion"`), plus `hat`/`attempt` on the plan-ingestion writer | #209 defect 1: one of the two LEXICAL ingestion lints (`unenumerated-quantifier`, `clause-count-overrun`) had already computed a lossless, lint-clean rewrite of the text it objected to, and the harness APPLIED it (`plan_ingestion.repair_criteria`) instead of refusing the whole proposal and re-asking the hat. Two writers, one event name and a `source` field naming which acted (the same shape `task.dependency_edge_rejected` uses): `"plan-ingestion"` for a planner's own `successCriteria`, pre-pass, emitted per attempt whether or not some other lint then refused the same proposal; `"cure-insertion"` for a curable finding's `cured_when` at the point `state.insert_cure_tasks` turns it into a cure task's criteria. Never emitted when the computed rewrite is one of the two ladder fallback constants -- those are advice and one of them replaces the whole criterion, so the plain refusal stands instead |
| `cure.criteria_carried` | `taskId`, `supersedes`, `rootId`, `clause`, `ruling` (the operator ruling file, absent when the clause is the cure's own `cured_when`), `source` (`resolver` or `steer`) | v0.43 requirement A.4: a task inserted by a resolver plan edit or a steer `task-insert` that `supersedes` a review cure (`state.is_review_cure`) had that cure's effective `cured_when` appended to its `successCriteria` (`state.carry_cure_criteria`) -- the `cured_when` of the nearest review-cure task on its `supersedes` chain (`rootId`; never a reopened earlier pass's root), the operator's `amend` ruling's text instead when one replaced the criteria, along the replacement chain two hops included, and nothing for a waived cure. One event per superseded cure whose clause was appended, emitted only once the edit is accepted (a refused edit, a contract attempt the ladder rejected and a steer insert the tool refused emit none); a task whose criteria already hold the clause verbatim is left as it was and emits none. The carry runs while the edit is normalised, before the resolver's amendment-backing check and the lint, so each sees the criteria the application writes |
| `cure.sweep_reopened` | `taskId`, `oldStatus`, `cureTaskIds` | PRD v0.29 requirement B.2/B.3 (#280, task 003): the SAME `insert_cure_tasks` call that just appended `approach.cure_pass`'s own cure task(s) also re-opened a `tasks[].sweep: true` task that was `validated`/`completed` -- `taskId` the sweep's own id, `oldStatus` what it held immediately before, `cureTaskIds` every cure task id this pass inserted (not only the one whose finding happened to name the sweep's path, since the sweep's `dependsOn` edge is added for every cure task this pass inserted). Its pre-cure head lands in `preCureHeads`/`preCureStatuses` and on `task.pre_cure_head_recorded` the same way a lane-evidence record's does. A sweep this SAME pass's `invalidates` walk already re-opened (because the sweep's own path is named in some finding's `invalidates`) is re-opened once, not twice -- it gets exactly one of these events (its `oldStatus` the status it held before the call began, snapshotted before the walk ran) and no second `preCureHeads` write; a sweep that was not `validated`/`completed` to begin with gains only the `dependsOn` edge, with no event |
| `contract.recovered` | `hat`, `source` (currently always `"fenced"`), `taskId` | PRD v0.29 requirement C.1 (#281, task 005): `_step_worker`'s last non-blank line was not a JSON **object carrying a `verdict` key** at all (never merely schema-invalid -- a present-but-invalid `verdict`, e.g. `{"verdict": "done"}` or `{"verdict": null}` (key presence decides, never the value), skips this path entirely and takes the pre-existing generic schema ladder instead, which emits `contract.violation`/`contract.agent_fault`, not this event, even when ITS own recovery happens to land on the same fenced block), and `_extract_validated_fenced_payload` found and validated a fenced ```json block elsewhere in the reply -- the iteration-22 shape. The recovered payload is used exactly as if it had been the last line, with no model call at all |
| `worker.verdict_absent` | `taskId` | PRD v0.29 requirement C.3 (#281, task 005): the worker reply's last non-blank line was not a JSON **object** at all -- plain prose, a bare JSON scalar/list, or the retired `<promise>COMPLETE</promise>` whole-plan marker. Never fired when the last line IS a JSON object, with or without a usable `verdict`: a verdict-less object instead enters the ladder (shape 2 above) and this event never fires for it even when that ladder exhausts unrepaired -- `contract.agent_fault` is that path's own record. No model call, no ladder, and the reply text itself is never carried on this event |
| `review.verdict_recomputed` | `approach`, `claimed_verdict` (always `"rejected"`), `computed_verdict` (always `"verified"`), `residual_count`, `residual_findings` (the residual entries verbatim) | Task 002 (requirement A.2, #110), DoD predicate 3: review's own payload claimed `verdict: "rejected"` but its structured findings channel computed `verified` under `findings.compute_verdict` -- i.e. not one finding is `severity: "blocking"` -- so `LoopSupervisor._review_verdict` recorded the correction and the approach was treated as verified on the hat's OWN findings rather than on its over-cautious word. One-directional, like its sibling below: the engine only ever corrects a refusal INTO a success on the findings, never a success into a refusal. Snake_case payload keys, the spelling that sibling then copied |
| `review.verdict_synonym_normalised` | `approach`, `claimed_verdict`, `normalised_verdict` | #209 defect 2: the review payload's `verdict` was one of `transitions.NEGATIVE_VERDICT_SYNONYMS` (`fail`, `failed`) -- a word outside `HAT_SCHEMAS["review"]`'s two-word enum that plainly meant this contract's own NEGATIVE verdict -- so `_review_contract_ladder` rewrote it to `rejected` in place before its own early-exit check, and the reply became a real rejection with no re-ask and no `contract.violation` instead of exhausting the ladder. The audit trail keeps what the hat LITERALLY said: `claimed_verdict` is the word replaced. Snake_case payload keys deliberately, matching its sibling `review.verdict_recomputed` in the same namespace. One-directional by construction -- no synonym maps to `verified`, so a wrong guess can only ever land on the negative word. What it lands on is then treated exactly like a literal `rejected`, which still includes `_review_verdict`'s recorded correction of an over-cautious refusal (`review.verdict_recomputed`: a `rejected` claim whose findings are ALL `severity: "residual"` is recomputed to `verified`) -- so a hat that writes `fail` while filing only residual findings can still reach `succeeded`, on its own findings, exactly as it would have with the compliant word. Making the illegal word BINDING where the legal one is correctable would be a second, undeclared verdict vocabulary |
| `mid_plan_review.suppressed_phased` | `approach` | v0.43 requirement A.5: the approach's plan declares phases, so the mid-plan review episode is suppressed (`_mid_plan_review_due` is false) whatever `mid_plan_review` says; emitted once per phased approach when the approach enters the worker state, vigilant or not, with the flag on or off, once across a restart (`status.json` `midPlanReviewSuppressedPhased`). An unphased plan never emits it |
| `pre_review_gate.passed` | `approach`, `passId`, `judge`, `planPhase` (phase passes only), `exitStatus` (`0`), `timedOut` (`false`), `repairTaskId` and `rerun` (`true`; only for the rerun after a repair) | v0.43 requirement A.3: the project's `pre_review_gate_cmd` exited 0 for a granted cure pass whose cure tasks and replacements had settled; the pass carries on to its confirmation review. Emitted by `LoopSupervisor._run_pre_review_gate_if_due`, once per episode (none for an episode an abort ended) |
| `pre_review_gate.failed` | `approach`, `passId`, `judge`, `planPhase` (phase passes only), `exitStatus` (`null` on a timeout), `timedOut`, `outputTail` | v0.43 requirement A.3: the gate exited non-zero or ran past its timeout (the iteration cap or the job's remaining time, whichever is less); `outputTail` is the last 4,000 characters of its output with every known secret redacted. The first failure of a pass also carries `repairTaskId` (the one repair task it inserted; the hold stays); a failed rerun carries `repairTaskId` and `rerun` (`true`), and releases the hold: the pass carries on to its confirmation review |
| `review.finding_downgraded` | `approach`, `clause`, `evidence` | v0.27 requirement B.3 (#274, task 006); cure-01-01 (VG-01): on a CONFIRMATION review (`LoopSupervisor._is_confirmation_review` -- at least one `cure-lineage.json` entry naming the approach under review has `kind: "granted"`, and the rule reads the most recent of those, `LoopSupervisor._latest_granted_cure_pass`; a `kind: "remedy"` entry, a REFUTED-petition remedy insertion, never triggers this on its own and never replaces or narrows which granted pass's own findings the rule below reads), a `severity: "blocking"` finding carrying no `reopens` value that resolves to one of the current confirmation section's own listed cure task ids (cure-01-02-2, PRD B.3/B.5: `LoopSupervisor._confirmation_review_listed_cure_task_ids`, itself keyed on that same most recent GRANTED pass; an unrelated or unresolved `reopens` string is treated exactly like no `reopens` at all) and no `regression: true` (the failure is caused by a change inside the diff range the confirmation review was told to check) is downgraded to `severity: "residual"` BEFORE the verdict is computed -- `findings.apply_confirmation_review_downgrade`, applied inside `LoopSupervisor._review_findings_channel`, so every reader of that list (`_review_contract_ladder`'s entry check and re-ask validation, which run BEFORE `_review_verdict`; `_review_verdict`'s schema/contract checks and its `review.verdict_recomputed` residual-recomputation branch; `_review_success_verdict_label`, `_review_rejection_signature`) sees the post-downgrade severities -- a `{"verdict": "verified"}` reply beside an unlinked blocking finding is therefore accepted without a re-ask. Emitted once per downgraded finding per review pass, however many times the channel is re-read. `reopens`/`regression` are both optional, undeclared-required additions to `FINDING_SCHEMA` -- no new REQUIRED field. Two things always stay blocking with neither field, never downgraded: an exposed secret, and a requirement whose behaviour is absent altogether (`findings.confirmation_review_exempt`, reading the finding's own optional `always_blocking_exception` field -- `"exposed_secret"` or `"absent_behavior"`, its only two accepted values -- never a text match over `clause`/`evidence`). Never emitted on a first review of an approach (no GRANTED `cure-lineage.json` entry yet) or from the bounded mid-run adjudication episode or mid-plan review (`mid_run=True`; neither folds in the confirmation-review section) |
| `review.accepted_findings_unavailable` | `approach`, `reason` | PRD v0.43 A.2.1: the engine holds no trustworthy record of the accepted review's findings (`artifacts/review-accepted/held.json` says `unavailable`, or could not be written) -- the files could not be read (when the accepted dispatch's last runner start began, or when it returned), another writer of the findings files was alive while that start or the answering contract re-ask ran, the record could not be written, or a repaired contract re-ask ran over findings files that could not be put back first -- so no finding-derived cure is derived from them. Optional, additive |
| `task.dependency_repointed` | `taskId`, `removed` (the ids dropped, sorted), `added` (the ids gained, sorted), `dependsOn` (the new full list), `reason`, `source` (`"worker-repoint"`, `"cure-insertion"`, `"steer-replacement"` or `"resolver-replacement"`) | #209 defect 7, widened by task 003 (requirement E.1) and task 004 (requirement E.2): an existing task's whole `dependsOn` list was replaced -- from a worker's own optional `proposed_task_updates` report (`state.apply_worker_dependency_repoints`, `source: "worker-repoint"`), or from one of two engine-driven re-points that both write `source: "cure-insertion"`: `state._repoint_dependents_onto_cure_task`'s dependent-repointing of a cure insertion, and `petitions.apply_confirmed_petition_adjudications` adding a CONFIRMED entry's `replacement_task_id` to each dependent of the `petitioned` task it settles (the settled edge stays, so `removed` is empty) -- one event per dependent whose write actually changes, either way -- the ACCEPTED-write sibling of `task.dependency_edge_rejected`, whose `taskId`/`reason`/`source` field names it copies. Standing for the worker-repoint write is `state.task_blocked_by`'s own derived doom over a `pending` task; only a `failed`/`skipped` edge may be dropped and the replacement may name none at all; the entry's mandatory `reason` also lands on the task's own `notes`, because the lint can check the graph's shape but never the semantic claim that the new edge carries the dead one's work, so this event plus that note are what let review and the operator judge it after the fact. Standing for a `"cure-insertion"` write is either the finding's own naming of a `failed` task in its `clause`/`evidence`, or a CONFIRMED petition adjudication naming the `petitioned` task's own obligation; its `reason` is a fixed sentence naming what covers the removed task's scope (or, for a CONFIRMED settlement, naming the replacement), and lands on `events.jsonl` only, never on the dependent's own `notes` |
| `petition.remedy_task_inserted` | `approach`, `obligation`, `taskId`, `finding` | #209 defect 4: a REFUTED petition adjudication whose remedy is WORK (`remedy_type` resolving to `substance`) became one cure task (a chain of them for a marked list longer than five items, PRD v0.43 A.6: one event per part, each `finding` carrying `chain_part`/`chain_parts`), through the same `state.insert_cure_tasks` call review's own cure pass makes (`petitions.refuted_remedy_cure_findings` decides, `LoopSupervisor._insert_refuted_remedy_tasks` writes) -- one line per inserted task, `finding` the synthesized blocking-finding record verbatim, mirroring `approach.cure_pass`'s own `findings` key. Emitted from the mid-run adjudication episode (§4.6) and from an ordinary run-ending review pass alike (v0.23 requirement D.2, task 019, #220 -- before that task the call was restricted to the mid-run episode, the one dispatch site whose inserted task the worker loop was guaranteed to act on; v0.23 requirement D.1's own new `review_cure_pending_at_verified` terminal-success blocker for a non-terminal `review-cure`-origin task made an approach-end insertion safe too), and it increments NEITHER `curePasses` nor `gateCurePasses`, so a remedy can never spend `cure_pass_ceiling` out from under review's or the peer verdict gate's own cure pass |
| `task.verify_skipped_exhausted` | `taskId`, `validationAttempts`, `limit` | a task reached the verify dispatch in `awaiting-validation` with its verify budget already spent (`validationAttempts >= VALIDATION_ATTEMPT_LIMIT`); no verifier ran, and the task moved to `failed` with `failureKind: validation-exhausted` in the same step |
| `task.un_reopened` | `taskId`, `previous` (always `"pending"`), `status` (the restored terminal status -- whichever of `"completed"`/`"validated"`/`"failed"`/`"skipped"`/`"superseded"`/`"petitioned"` (task 001, F04) the record genuinely held, read from `preCureStatuses`, never guessed from `cfg.vigilant`; since cure-01-05 (PRD requirement B.3/B.4, F05, #221) every one of the six is declared out of `pending` in BOTH variants, so the restore no longer depends on the verification mode in force), `source` (`"cure-reconciliation"` or, since v0.38, `"operator"`), `reason`, `file` (v0.38 C.2: the ruling file, present only for `"operator"`) | v0.23 requirement B.3 (task 007, #221): `state.apply_task_status_change` took the declared un-reopen edge (`transitions.is_un_reopen_transition`, `TASK_STATUS_TABLE["pending"]`) -- `pending` back to a record's own pre-reopen terminal status -- instead of the generic `amendment_status_applied` audit event every other transition through that function still emits; the engine's own restore carries `source: "cure-reconciliation"` (v0.23 requirement B.4, task 008, #221), naming `LoopSupervisor._reconcile_pre_cure_heads` -- the completion-path hook that diffs a re-opened record's persisted `preCureHeads` sha against HEAD, on the cure task's OWN completion, and takes this edge only for a record none of whose cited paths that diff touched, and only once every cure task that re-opened that record at the same baseline has landed -- because this restore is the engine's OWN reconciliation of a status it itself persisted, never a caller's claim: an amendment ruling's `"operator"` source and the steer hat's `"steer"` `task-update` source reach the SAME `apply_task_status_change`, but `transitions.task_status_report_errors` refuses the un-reopen edge for every caller other than this reconciliation branch (`allow_un_reopen_restore=True` only when `source == "cure-reconciliation"`, cure-01-05-2, #221, generalized to every non-engine caller at `88fe9d69`) and, since v0.38 (#306, #320), an operator status ruling (`ralphctl amend <run> <task> --status <s>`, `source: "operator"`, `cure_reopened=True` when the task is in `preCureStatuses`) -- so `task.un_reopened`'s `source` reads `"cure-reconciliation"` for the engine's own restore and `"operator"` for an operator ruling, never `"steer"` and never a hat's; for `"cure-reconciliation"`, `reason` names those cure task ids, the diffed sha range and that no cited path was touched, and for `"operator"` it is the ruling's own reason. Never emitted for the ordinary `pending -> in-progress` claim edge, which keeps `amendment_status_applied`/no event exactly as before |
| `amendment.refused` | `file`, `taskId`, `previous`, `status`, `reason` | v0.38 C.2 (#306): the engine refused an operator status ruling (`ralphctl amend <run> <task> --status <s>`) when it applied it -- the task's status moved after the ruling was recorded, so `state.task_status_change_refusal` (the check `ralphctl amend` runs at record time, C.1) now refuses it; `reason` is that check's own text. Emitted once per distinct `(file, previous, status, reason)` (alongside the existing `log` line), and not at all once a ruling for the same task recorded after it has taken effect. `ralphctl amend <run> --list` shows the ruling as `refused: <reason>`, and `ralphctl status` prints one line naming it (`refusedRulings` in `--json`) until a later ruling (by ruling file order) for that task is applied (`amendment_status_applied` or `task.un_reopened` with `source: "operator"`) |
| `task.reopened` | `taskId`, `previous` (`"failed"` or `"petitioned"`), `status` (`"pending"`), `source` (`"operator"`), `file` (the `--reopen` ruling), `approach`, `oldCriteria`, `newCriteria` | v0.42 B.3: an operator `ralphctl amend <run> <task> --reopen --file <ruling>` took effect; emitted once per ruling file. A reopen of a task in another status is an `amendment.refused` event with `mode: "reopen"` instead |
| `plan.external_edit_refused` | `message` (names `steer` and `amend --reopen`), `taskIds` (up to 20 ids whose entry differed), `viewReadable` | v0.42 B.3.2: immediately before a plan write refreshed the `tasks.json` view, the view differed from the previous authoritative plan (a host edit); the refresh restored it. Any differing view is reported, whatever its shape (unparseable, `"tasks": null`, unusable ids: `viewReadable` false unless the view is a JSON object; `taskIds` names only what it can). Nothing is emitted for an ordinary refresh. The operator is also notified, best-effort |
| `petition.form_reverify_recorded` | `taskId` | v0.43 A.7: review REFUTED the `petitioned` task's petition with a `form` remedy; the task stays `petitioned` and carries `tasks[].formReverify` |
| `petition.form_reverify_cancelled` | `taskId`, `reason` (`settled`, `superseded`, `status_<status>`, `task_gone`) | v0.43 A.7: the pending form re-verification was dropped before its verdict applied; the newer decision stands |
| `petition.form_reverify_decided` | `taskId`, `outcome` (`validated` or `failed`) | v0.43 A.7: the one engine-run verify of the task's own criteria decided it; a pass also records the remedy as one debt row |
| `task.dependents_repointed` | `successor`, `superseded`, `taskIds` (the dependents re-pointed from `superseded` to `successor`), `source` (`"steer-replacement"` or `"resolver-replacement"`) | v0.43 A.6: a single steer `task-insert`, or a resolver `plan_edit` inserting exactly one task, that `supersedes` exactly one `failed` or `petitioned` task took over that task's dependents (`state.apply_replacement_repoints`; the resolver's `LoopSupervisor._repoint_resolver_replacement`); emitted once the edit is accepted, after one `task.dependency_repointed` per dependent; never emitted when nothing was re-pointed |
| `task.petition_superseded` | `taskId`, `successor`, `redirected` (ids of the tasks re-pointed from `taskId` to `successor`), `source` (`"engine-supersession"`) | v0.42 B.1: the engine moved the `petitioned` task `taskId` to `skipped` because the `validated` task `successor` names it in `supersedes` (`state.apply_petition_supersession`); the skipped task records `supersededBy`. Emitted once per task; never emitted without a validated successor |

**A run's terminal `state` event is appended before the status.json write
that makes `state` itself read as terminal (task 006, #169).**
`LoopSupervisor._finish()`'s non-reflect branch, `_promote_finishing_state()`,
and `_promote_recorded_finishing_state()` -- the three places `state` is ever
set to `succeeded`/`failed`/`aborted` -- each call `self.run.emit("state",
state=...)` immediately before the matching `update_status(state=...)`, never
after. A reader that polls `status.json` until it sees a terminal `state` and
only then reads `events.jsonl` for the matching event is therefore guaranteed
to find it already there; the reverse order (write first, event later, as
`engine/main.py` used to do once `run_job()` had already returned) could let
such a reader observe the terminal status with no event to explain it yet.

```json
{"id": 1, "ts": "2026-08-18T18:01:26Z", "type": "phase", "phase": "planning", "approach": 1}
{"id": 2, "ts": "2026-08-18T18:01:26Z", "type": "iteration.start", "number": 1, "phase": "planning", "model": "amazon-bedrock/eu.anthropic.claude-opus-5"}
{"id": 3, "ts": "2026-08-18T18:05:40Z", "type": "task", "taskId": "001", "oldStatus": null, "newStatus": "pending"}
```

### 5.5 Iteration records

`iterations/NNNN/meta.json` is written twice: once before the agent starts (so a
killed iteration still says what it was doing) and once when it ends.

A slot can hold more than one attempt. An engine killed mid-iteration leaves its
directory without an `endedAt`, so the resumed engine reuses that number
(§4.2) — and `RunDir.begin_iteration_dir()` moves whatever the dead attempt
wrote into `iterations/NNNN/attempts/NN/` (2-digit, oldest first, the same shape
as `approaches/NN/`) before the new attempt writes a byte. The archive is a
record *of* an iteration, never an extra one: no counter, budget or numbering
seed reads it, and `ralphctl iteration`/`GET /iterations/{n}`-backed detail
report it as `archivedAttempts` (`0` for a slot attempted once). Archiving is
best effort — a run dir that refuses the move logs a warning and the iteration
still runs.

| field | type | meaning |
|---|---|---|
| `number` | int | iteration number, matching the directory name |
| `phase` | string | `planning` \| `worker` \| `verify` \| `review` \| `reflect` |
| `model` | string \| null | the model reference the engine *requested*; `null` means the agent's own default |
| `modelResolved` | string \| null | the `provider/model` reference the iteration's own messages reported — the answer when `model` is `null` |
| `modelRaw` | string \| null | the provider's own id, when it differs from the resolved reference |
| `harness` | string | the agent harness the iteration ran on, `pi`, `claude-code` or `codex`; absent from an iteration recorded before v0.30. `ralphctl iteration` and the hub print it beside the model (§11) |
| `thinking` / `effort` | string | the thinking or effort level the dispatch handed the harness, written only when the resolved bundle carries one (a bundle never carries both; `thinking` is the `pi --thinking` / Claude level, `effort` the OpenAI-family one). Absent for a hat with neither and for an iteration recorded before the field. `iteration_detail` returns both (`null` when absent) plus `thinkingDisplay`: `thinking: <level>`, `effort: <level>`, or the empty string. `ralphctl iteration` and the hub print `thinkingDisplay` beside the model (§11) |
| `approach` | int \| null | the approach this iteration belongs to |
| `startedAt` / `endedAt` | string | UTC ISO-8601; a missing `endedAt` means the iteration never finished |
| `steeringDelivered` | array | steering file names this iteration's prompt carried |
| `steeringConsumed` | array | of those, the names its clean outcome marked applied (§4.6); empty for a failed/interrupted attempt, whose notes stay pending |
| `exitCode` | int \| null | agent process exit code; negative for a signal, `null` if it never spawned |
| `interrupted` | bool | ended by `SIGINT` (operator, timeout or watchdog) |
| `timedOut` | bool | the full per-iteration timeout fired |
| `spendInterrupted` | bool | v0.39 (#321): the runner ended the iteration because its running cost reached a spend cap (`timedOut` is `true` too: the `iteration_timeout_s` kill path, §4.5). Present only then |
| `noTrafficTimeout` | bool | the startup watchdog fired: zero observed agent traffic |
| `sawComplete` / `sawVerified` | bool | the marker was the final non-blank line of the final assistant text (§4.3) |
| `error` | string \| null | the agent's own error text, or the engine's |
| `faultClass` | string \| null | the engine's verdict: `null` (no failure), `"infra"` or `"work"` |
| `usage` | object | this iteration's tokens and cost markers |
| `verifiedTask` | string | verify iterations only: the task under verification |
| `verifyOutcome` | string | verify iterations only: `pass` \| `fail` \| `error` |

`faultClass` sits next to the raw signals it was derived from, so an operator can
see *why* an attempt was retried and refunded without re-deriving the
classification from exit codes and token counts.

`iterations/NNNN/output.jsonl` is pi-shaped for every harness: a `claude-code`
iteration's SDK messages are normalised into the same events (`message_start`,
`message_update`, `tool_execution_start`/`_end`, `message_end` with `usage`), so
`ralphctl logs`, `log_merge`, `collapse_index`, the render index and
`state.count_tool_calls` read it unchanged. A `claude-code` iteration also
writes `iterations/NNNN/output.claude.jsonl`, the raw SDK stream, one
`{"kind": "<SDK class>", ...}` object per line. The engine scrubs it with the
same secret map as `output.jsonl`, so a value redacted from one is redacted from
the other. No consumer reads it: it is a forensic record, no reader globs `*.jsonl`
over an iteration directory, and deleting it changes no log, hub or cost output.

A `codex` iteration's `output.jsonl` is pi-shaped the same way, and the iteration
also writes `iterations/NNNN/output.codex.jsonl`: the raw `codex exec --json`
events, one per line, unwrapped from the `ralphd.codex_raw` envelope the wrapper
prints them in, scrubbed with the same secret map. The pi events go to
`output.jsonl` only and the raw events to `output.codex.jsonl` only; nothing
reads the latter. Before it starts a turn the `codex` wrapper runs
`<cli> --version` (the CLI is `$RALPHD_CODEX_CLI_PATH`, else `codex` on `PATH`)
and compares the version to `config.CODEX_MIN_VERSION` (`0.156.1`; `config.CLAUDE_CODE_MIN_VERSION` is `2.1.312`, each checked against its own CLI's reported version) with
`ralphd.cli.versions.compare_versions`, the helper the `claude-code` gate also
uses. A CLI below it ends the iteration in-band with `codex_version_too_old`
(output present with no version in it too), and no binary with
`codex_cli_not_found`; both end as an error `message_end`, exit 1, with no turn
started. A probe that could not finish (timed out after `PROBE_TIMEOUT_S`, or an
`OSError` although the file exists) ends in-band with `codex_version_probe_failed`
instead, and one that printed nothing at all with `codex_version_probe_empty`: see
the three probe outcomes in §8.3.

A `codex` iteration ends by one of these rules, which the wrapper applies to the
`codex` exit code and to the events it saw. Success is a `turn.completed` event
**and** exit 0. Exit 0 with no `turn.completed` (what SIGTERM produces) is an
error result: the wrapper exits 1 with an error `message_end` whose
`errorMessage` is `codex exited 0 without a turn.completed event`, never a clean
iteration. A `turn.failed` event gives its own error `message_end` and exit 1.
An exit other than 0 with neither a `turn.completed` nor a `turn.failed` is an
error result whose `errorMessage` is `codex exited <code> without a turn.failed
event: <last stderr line>`, the last non-blank line of `codex`'s stderr (masked
like the rest of `stderr.log`, which is `scrub_text`-scrubbed). Abort: the wrapper runs `codex` in its own
process group and installs a SIGINT handler; on SIGINT it signals the `codex`
group, ends the stream with a `message_end` whose `stopReason` is `aborted`
(`errorMessage` `aborted`) and exits 130; a `codex` still alive after the
5-second grace (`INTERRUPT_GRACE_S`) gets SIGKILL on its group and the wrapper
exits 130 regardless, so no child of `codex` outlives the iteration. After a
timeout, a no-traffic timeout or an interrupt `CodexRunner` also SIGKILLs
whatever is left of the wrapper's group. An `iteration_timeout_s` kill keeps
every file the agent wrote in the workspace and leaves no completion claim: the
result is `timed_out`, its exit code is not 0, and `CodexRunner` discards the
reply text, so a `verdict` line or the whole-plan marker the agent streamed
before the cap is never read by the engine.

`codex` quotes no price, so `CodexRunner` (which the engine builds with the run's
resolved `pricing` source, the same one `PiRunner` gets) prices each `message_end` that billed tokens. A model with a
rate in the operator's `pricing:` map gets `costUSD` (`costPriced: true`); a model
only a built-in table in the `PricingChain` knows is priced by the same
`PricingSource.derive` that prices pi's unpriced calls, into `costDerivedUSD`
(`costDerived: true`, `costPriced: false`); a model with no rate at all is
recorded unpriced as pi records it (`costPriced: false`, `costDerived: false`,
no `costUSD`), never as free; a route the map declares `free:` is a priced
`$0`. Every case carries `costBasis: metered` (`state.COST_BASIS_METERED`), and
the loop stamps the payer and basis from `JobConfig.billing_for("codex")`.

```json
{
  "number": 1, "phase": "planning", "approach": 1,
  "model": "amazon-bedrock/eu.anthropic.claude-sonnet-5",
  "startedAt": "2026-08-19T16:43:46Z", "endedAt": "2026-08-19T16:44:08Z",
  "steeringDelivered": [], "steeringConsumed": [], "exitCode": 0, "interrupted": false,
  "timedOut": false, "noTrafficTimeout": false,
  "sawComplete": false, "sawVerified": false,
  "error": null, "faultClass": null,
  "usage": {"input": 8, "output": 1774, "cacheRead": 11991,
            "cacheWrite": 5431, "totalTokens": 19204,
            "costUSD": 0, "costPriced": true}
}
```

`output.jsonl` beside it is the agent's raw NDJSON transcript, appended as the
process streams (`message_start`, `message_update`, `message_end`,
`turn_start`/`turn_end`, `tool_execution_*`, `agent_start`/`agent_end`, ...).
Lines are large — full message snapshots — so the stream reader is configured for
16 MiB lines, and every line is scrubbed of known secret values before it is
written.

**`src/ralphd/log_merge.py` is the single reader of these files.** A run's
transcript is not one file, so `merge_entries()` concatenates every iteration's
`output.jsonl` in order and synthesizes a `ralphd.iteration` boundary line
(`event: "start"` / `"end"`, carrying `number`, `phase`, `model`, `approach`,
`startedAt`, and on the end boundary `exitCode`, `error`, `usage`, `endedAt`)
around each one. That boundary is derived from `meta.json` and never stored; the
end boundary appears only once `endedAt` exists, so a live iteration renders
open-ended, and an iteration with an unreadable `meta.json` is skipped rather
than half-rendered. Both the engine's log route and the host-side CLI and hub
call this one module, which is why they emit byte-identical lines for the same
run dir. Scrubbing is injected rather than assumed: the engine re-scrubs on
serve, a host-side reader gets the bytes as written.

### 5.6 The persisted start config

`~/.ralphd/configs/<run-id>/` is everything the run was started *with*, separated
from everything it has *done*, and is mounted read-only at `/config`.

```
~/.ralphd/configs/<run-id>/
├── job.yaml           # the JobConfig document: budgets, flags, models, pricing
├── prd.md             # the PRD, copied into the run dir on first start
├── creds/             # *.env credential files, placed at ~/.creds in-container
├── skills/            # skill directories made available to the agent
├── pi/                # agent configuration, e.g. models.json
├── prompts/           # optional operator overrides of the phase prompts
├── llm-wiring.json    # resolved LLM env + mounts for this run, mode 0600
├── env-wiring.json    # resolved --forward-env/--llm-env/--env pairs, mode 0600
└── auto-resume.json   # the start-time auto-resume opt-in
```

**This directory is what `resume` re-reads.** A resume replaces the container,
never the config dir, so the run continues under exactly the configuration it
started with. That only works because the *resolved* wiring was recorded rather
than re-derived: `llm-wiring.json` holds the LLM `mode`, the resolved `env` map,
the `mounts` list and the resolved `--llm-header` `headers` map (task 045,
#177, empty/absent when none was ever resolved), and `env-wiring.json` holds
the `extra_env` list of
resolved `name=value` pairs in the exact order the flags were applied at start
(forward-env, then llm-env, then env), so a later duplicate name wins on replay
exactly as it did the first time. Both are mode `0600`, live outside the run dir
and are served by no route; only their key *names* are ever surfaced.

Because `/config` is read-only in a real container, runtime configuration changes
go to a container-local writable overlay instead (`overlay_or_config()`: overlay
first, then `/config`, then the built-in default). Nothing in the overlay
survives the container, which is the point — `job.yaml` and the wiring files stay
the record of how the run was started.

### 5.7 Schema version and migration

`status.json` carries a `schemaVersion`; the engine build carries
`CURRENT_SCHEMA_VERSION` (`1`). At startup, after taking the run-dir lock and
before touching anything else, `RunDir.check_schema_version()` reads the recorded
version — treating an absent one as `0` — and refuses to start when it is *newer*
than the build knows, exiting with a distinct documented code and touching
nothing on disk. An older engine must never interpret a newer run dir by
guessing.

Reading in the other direction is a compatibility requirement, not a migration
step: a build reads any run dir recorded at or below its own version, directly and
without rewriting it. A field this contract lists may be absent from such a run
dir, and readers treat that absence as "not known for this run" rather than as a
third state. `health` and `infraWait`, the two that would otherwise force a third
case, are written on the very first status write of every run, so a consumer of a
live run never has to.
## 6. Job configuration

A job's configuration is a directory on the host — `<registry>/configs/<run-id>/`
(default registry `~/.ralphd`, `$RALPHD_REGISTRY` overrides it) — bind-mounted
**read-only** at `/config` in the job container. `ralphctl start` materialises it
once; every later `ralphctl resume` reuses the same directory over a fresh
container, which is why the config dir, not the container and not the operator's
shell, is the durable record of how a job was wired.

```
<registry>/configs/<run-id>/     ->  /config  (ro)
├── prd.md              the brief, verbatim as handed to `start --prd`
├── job.yaml            budgets, flags, model tiers, retry policy, pricing
├── prompts/<name>.md   optional phase-prompt overrides (operator-placed)
├── skills/<name>/      one directory per skill, each with a SKILL.md
├── creds/              <name>.env and <name>.vars files + recognized extras
├── pi/                 pi provider config (models.json, settings.json, auth.json)
├── llm-wiring.json     resolved `--llm` env + mounts        (0600, host-only)
├── env-wiring.json     resolved --forward-env/--llm-env/--env (0600, host-only)
└── auto-resume.json    the run's `auto_resume` opt-in       (plain, host-only)
```

The last three are **host-side only**: `ralphctl` reads them, nothing in the
engine opens them, and no HTTP route returns them. Everything else is job input
the engine reads at startup and — for prompts, skills and creds — again on every
iteration.

Because `/config` is read-only, runtime mutations pushed through the API land in a
container-local **writable overlay**, `$HOME/.ralphd/config-overlay/` by default
(`RALPHD_CONFIG_OVERLAY_DIR`), and every config-relative read resolves in one
order: overlay → `/config` → builtin default. The overlay disappears with the
container, which is deliberate — it can never mutate the operator's input, and it
is never where a secret becomes durable.

### 6.1 The PRD

The PRD is the job's contract with the agent, and it carries three things — a weak
PRD is weak in one of them:

- **The brief** — what to build, against which workspace, at which commit.
- **The standing rules** — git policy, credential handling, testing bar, what the
  agent may not touch, what is out of scope. Re-read by every iteration; the only
  project-specific policy the loop has.
- **The definition of done** — the checkable conditions under which review may
  return `VERIFIED`. Without them, review has nothing to hold an approach against.

`ralphctl start --prd <file|->` reads the file (or stdin) and writes it
**verbatim** to `<config-dir>/prd.md`; the engine copies it once to
`<run-dir>/prd.md` at startup if that file does not already exist, so a resume
keeps the run dir's copy. Every phase prompt names the PRD's path rather than
inlining it, and the agent reads the file. From the second approach onward the
prompt points at `<run-dir>/composite-prd.md` instead — the PRD plus the history
of rejected approaches, engine-generated, never an authored input.

**Operator prohibitions belong in the PRD**, not in the prompts, which are generic
and shared by every job. The PRD is where "do not `git push`", "do not touch the
host user's `~/.ralphd`" and "no hardcoded endpoints or org names in code or
examples" live. The most important class is about the engine itself, because the
agent runs inside it:

> **You are running INSIDE a ralphd engine.** The engine driving this job is
> PID 1 of this container; its live run dir is `/run/ralphd`, its config is
> `/config`. NEVER kill by pattern — `pkill`/`killall` matching
> `ralphd-engine` (or anything broad) SIGTERMs PID 1 and aborts this job.
> Kill only specific PIDs of processes you started. Any engine you launch for
> testing must get `RALPHD_RUN_DIR`, `RALPHD_CONFIG_DIR`,
> `RALPHD_WORKSPACE_DIR`, `RALPHD_PORT` pointed at temp dirs.

The engine has its own self-protection — argument parsing with no side effects, an
exclusive `flock` on the run dir — but the prohibition is what stops the agent
trying in the first place; a job's own verifier killing its engine by pattern is
an observed failure, not a hypothetical one. `docs/prds/` holds the real,
byte-identical PRDs ralphd was built with, including a pair that differ only by
these rules.

### 6.2 job.yaml

`job.yaml` is the engine's whole scalar configuration. `ralphctl start` composes
it from flags, template and registry defaults and writes it once; the engine
loads it with `JobConfig.load()` (`engine/config.py`), which is `yaml.safe_load`
plus a per-field env override pass. `ralphctl`'s writer emits one
`key: <json-value>` line per non-null field, which is why a real file looks like
this:

```yaml
run_id: "est6534-impl-phase3-models"
iterations: 500                 # shared budget across planning/worker/review/verify
max_approaches: 40              # review may reject and restart this many times
vigilant: true                  # verify every completed task before the job can pass
on_complete: "exit"             # tear the container down at a terminal state
reflect: true                   # one extra `reflect` iteration after the verdict
model: "amazon-bedrock/eu.anthropic.claude-opus-5"          # plain default
models:                         # per-hat overrides (task 005); "model_overrides" is
  worker: "amazon-bedrock/eu.anthropic.claude-sonnet-5"     # an accepted alias
  verify: "amazon-bedrock/eu.anthropic.claude-sonnet-5"
thinking: "high"                # passed to pi as --thinking
iteration_timeout_s: 3600
job_timeout_s: 86400
```

A hand-written or template `job.yaml` is ordinary YAML (comments and block
structure are fine) — the JSON-per-line shape is just what the writer produces.
Every field:

| key | type | default | meaning |
|---|---|---|---|
| `run_id` | string | `unnamed-run` | run identity; echoed in status, events and the `on_complete_cmd` env |
| `iterations` | int | `25` | total iteration budget shared by all phases; infra-fault retries are refunded and cost none of it |
| `max_approaches` | int | `3` | how many times review may reject an approach and have the loop start a new one |
| `vigilant` | bool | `false` | verify each `completed` task against its `successCriteria` before the job may reach a verdict |
| `on_complete` | `exit` \| `idle` | `exit` | what the engine does at a terminal state; `idle` keeps the API up for debugging and is an explicit opt-in |
| `on_complete_cmd` | string \| null | `null` | shell hook run once, in-container, after the terminal state, with `RALPHD_RUN_ID`/`RALPHD_STATE`/`RALPHD_VERDICT` set; a nonzero exit is logged as an `error` event and changes neither the verdict nor the engine's exit code |
| `reflect` | bool | `false` | run exactly one extra `reflect` iteration after the verdict, writing a report and an optional prompt/skill diff to `artifacts/reflection/`; outside the budget gate, so it runs even on an exhausted budget |
| `job_timeout_s` | int | `28800` (8h) | wall-clock limit for the whole job |
| `iteration_timeout_s` | int | `2700` (45m) | wall-clock limit for one iteration |
| `model` | string \| null | `null` | plain default pi model ref (`provider/model-id`) every hat falls back to when it has no per-hat entry; `null` means pi's own default |
| `model_overrides` / `models` | map hat→ref | `{}` | per-hat model, beating `model`; keys are `planning`, `worker`, `review`, `verify`, `reflect`, `router` (`MODEL_HATS`). `models` is an accepted alias, merged into `model_overrides` once at load (the latter wins on a shared key). Settable in `job.yaml` directly, or from `start` with the repeatable `--model-for HAT=REF` flag (§10.2), which merges into this table over the `--template`'s and the registry's own `models:`/`model_overrides:` key. Task 006 retired the `model_strategy`/`fast_model` keys that used to feed a phase→tier preset table (`quality-first`/`cost-optimized`/`balanced`); a job.yaml still carrying either is translated deterministically into this table at load time (`engine.config._migrate_legacy_model_config`), never silently dropped |
| `thinking` | string \| null | `null` | pi `--thinking` level, e.g. `medium`, `high` |
| `thinking_overrides` | map hat→setting | `{}` | per-hat thinking/reasoning table (task 007, §4.7), same key vocabulary as `model_overrides` but never merged into it -- a model ref and its thinking setting are two independent axes. Each entry is either a plain `pi --thinking` string (the same vocabulary `thinking` speaks) or a provider-shaped object (`{thinking: ...}`/`{effort: ...}`); read together with `model_overrides` by `JobConfig.bundle_for`/`tiers.resolve_bundle` into a hat's `(model, thinking)` bundle. `job.yaml`-only |
| `model_tiers` | map hat→tier→leaf | `{}` | the hat x tier host map's own job.yaml surface (task 002, §4.7): one leaf per `(hat, tier)` rung a job.yaml wants to name explicitly, `hat`/`tier` drawn from `MODEL_HATS`/`tiers.TIERS` (`trivial\|normal\|hard`) and `leaf` shaped like a `model_overrides` entry widened with an optional `model` key (`{model: ..., thinking: ...}`/`{model: ..., effort: ...}`, or a plain ref string). A rung this table leaves unset falls through to `bundle_for`'s already-resolved bundle for that hat, so a job.yaml naming only `model`/`models` still collapses every rung to the same bundle -- see §4.7. Settable in `job.yaml` directly, or from `start` with the repeatable `--model-for-tier HAT:TIER=REF` flag (task 004, §10.2), which merges rung by rung into this table over the `--template`'s and the registry's own `model_tiers:` key |
| `harnesses` | map hat→harness | `{}` | the agent harness each hat runs on, one of `pi\|claude-code\|codex` (§4.7); `hat` is drawn from `MODEL_HATS`. An absent hat runs on `pi`, and an unrecognised hat name follows `planning`. A hat's tiers all share its harness. `start` writes the resolved map with every hat in `MODEL_HATS`, merging per hat, weakest to strongest: the LLM profile's `harness:` (§7.1) < the registry `config.yaml`'s `harnesses:` < the `--template`'s `harnesses:` < the repeatable `--harness-for HAT=NAME` flag (§10.2); an unknown hat or harness name in any layer exits `2`. `resume` replays the written map unchanged, and a job.yaml with no `harnesses:` key resolves every hat to `pi` |
| `spend_caps` | map level→hat→entry | `{}` | optional spend caps in USD (#321): two maps, `overall` (the run so far) and `per_approach` (one approach), each from a hat name to `{usd, source}`. A hat name is one of `MODEL_HATS` (`planning`, `worker`, `verify`, `review`, `plan_review`, `reflect`, `router`, `steer`, `verdict_gate`, `brief`, `resolver`) or the pseudo-hat `total` (every hat together), or a provider name matching `^[a-z0-9][a-z0-9._-]*$` (the provider half of a pi `provider/model` ref, e.g. `aigw-openai`), a key spelled as a hat name being that hat; any other key, level or a zero, negative or non-numeric amount is refused with the valid hat names, `total` and the provider shape. `source` is the layer that set the entry: `registry`, `template`, `flag` or `budget` (`ralphctl budget <run> --spend HAT=+USD|USD|none` and `--spend-approach` top up, set or remove an entry and write `budget`, so the change survives a `resume`; removing the last entry removes the key; the unpriceable refusal below applies to them too). `start` resolves per hat and per level, weakest to strongest: the registry `config.yaml`'s `spend_caps:` < the `--template`'s `spend_caps:` < the repeatable `--spend-cap HAT=USD` (overall) and `--spend-cap-approach HAT=USD` (per approach) flags (§10.2), so a flag for one hat replaces only that one entry; the registry and template layers write a bare number (`review: 20`). `start` writes the resolved map, and the engine reads caps from this key and nowhere else. A run with no caps writes no `spend_caps:` key and behaves as before. A provider cap from the registry or a template may name a provider that no model of the resolved lineup (each hat's plain model and every tier leaf) runs on: `start` accepts it and records it with its source, and it is inert (no iteration is charged to that provider, so it never exhausts and no `spend.exhausted` names it). `start` exits `2` when `--spend-cap` or `--spend-cap-approach` names such a provider, listing the providers in use, every hat name and `total`. `start` also exits `2` when a cap names a hat whose resolved model (its plain model and every tier leaf) has no rate in the operator `pricing:` map or the `price_strategy` table, a model declared in `free:` counting as priced: the message names the hat, its model and `no price in the pricing chain`. A `total` cap is refused when any hat of the lineup is unpriceable, naming each; a provider cap is refused when any lineup model on that provider is unpriceable, naming each hat and model. Both refusals come before any run directory exists, and `ralphctl budget --spend` and `PATCH /config/budget` refuse a provider no lineup model is on the same way as the flags (exit `2`, `422`), whether the spec sets, tops up or removes its cap, so an inert registry or template cap on an unused provider cannot be removed through `budget`, and refuse one set or topped up while a lineup model on that provider is unpriceable, naming each hat and model (exit `2`, `422`) |
| `dead_end_resolutions` / `dead_end_resolutions_per_task` | non-negative integers | `6` / `2` | v0.41 B (§4.6): how many times the resolver is dispatched per run and per task; a spent budget escalates the next dead end without dispatching it. Shown in `GET /config` as `deadEndResolutions` / `deadEndResolutionsPerTask` |
| `dead_end` | `resolve` \| `pause` | `resolve` | v0.41 A (§4.6): who handles a dead end. `resolve` hands it to the resolver; `pause` parks `unreachable` and `validation_exhausted` in `awaiting_input` for the operator (`no_selectable` and `stagnation` behave as on 0.40 under `pause`; under `resolve` the resolver sees them first, a productive plan edit continues the same approach, a resolver `escalate` reply parks it on the dead-end question, and only an unresolved one it did not escalate takes the 0.40 graph-fault replan or archive and replan). `dead_end_source` (`default` \| `template` \| `flag` \| `resume`) records which layer set it; an unknown value is refused (`start --dead-end` exits 2 naming the choices) |
| `api_token` | string \| null | `null` | bearer token the API requires; `RALPHD_API_TOKEN` (how `start --api-token` delivers it) overrides |
| `infra_startup_timeout_s` | float | `150.0` | how long a phase may run with **zero** parseable pi events before the engine kills it as an infra fault instead of waiting out `iteration_timeout_s` |
| `infra_retry_backoff_s` | list[float] | `[2, 5, 15, 30, 60, 120, 300]` | sleep before each retry of the same phase after an infra-classified failure; the last value repeats. Fast at the start on purpose — a 30-second gateway blip should cost seconds, not minutes |
| `infra_retry_backoff_max_s` | float | `300.0` | cap on one wait, so the repeating tail polls at a 5-minute cadence through a long outage |
| `infra_retry_max` | int \| null | `null` | back-compat attempt cap, honoured **only** when set explicitly; `null` means "no cap — retry as long as the outage budget allows" |
| `infra_outage_budget_s` | float | `14400.0` (4h) | the real stopping rule: retries continue while one fault episode's accumulated wait stays under this. The episode clock resets on any successful iteration |
| `input_timeout_min` | number | `60` | v0.36 requirement E.1: the input timeout in minutes -- how long a run parked in `awaiting_input` waits for `ralphctl answer` before the engine takes the park's timeout outcome (§4.5). `0` = never (`expiresAt: null`). Written by `start` (`--input-timeout`, else the template's `input_timeout`, else the registry's `input_timeout_min`, else `60`) and rewritten by `ralphctl budget <run> --input-timeout N\|+N`, so a resume keeps it. `GET /config` shows it as `inputTimeoutMin` |
| `rate_limit_max_wait_s` | int | `86400` (1 day) | ceiling on the run's total rate-limit waiting (§8.4). A wait that would take the count past it does not start; the run ends `failed` with `ending: rate_limit_ceiling` (v0.36 requirement F.4), and `ralphctl resume <run> --rate-limit-wait +N` raises this key in job.yaml and resumes it; the count is per engine process, so the resumed run starts it from zero. Settable in flight with `PATCH /config/budget` `rateLimitMaxWaitS` (`ralphctl budget --rate-limit-wait`), which persists across a resume; `GET /config` shows it as `budgets.rateLimitMaxWaitS` |
| `rate_limit_preempt_utilization` | float | `0.95` | a `claude-code` iteration does not start while that harness's last rate-limit report is `allowed_warning` at or above this utilization (0–1); the loop waits for that window's reset first (§8.4). `GET /config` shows it as `budgets.rateLimitPreemptUtilization` |
| `pricing` | map | `{}` | host-side rate table, consulted only when the provider quoted no price (§7.3) |
| `billing` | map \| null | `null` | who pays for the run's tokens (#298), written by `start` as one JSON line `{payer, basis, profile, harness, subscription_payer}`: payer/basis each take the first of `--billing-payer`/`--billing-basis`, the named profile's `billing:` (§7.1) or, for `--llm host`, the registry `config.yaml`'s `billing:` block, then the fallback (the profile name / `host models.json`, and `metered`); `subscription_payer` comes from the registry block (default `claude-code subscription`). Never written for `--llm none`, never written to `llm-wiring.json`, and replayed unchanged by `resume`. `normalize_billing` repairs a hand-edited value with a warning and only a non-mapping degrades to `null`. `JobConfig.billing_for(harness, model)` gives the `(payer, basis)` the engine stamps on each iteration's usage (§8.6), by the hat's resolved model: a `claude-code` hat on a model the profile's `anthropic_compatible` block maps (E.6) is stamped with the profile's payer and the block's `metered`/`chargeback` basis, and `normalize_billing` keeps that basis for a mapped default model; the profile's own pair on its harness, `subscription_payer`/`subscription` for an unmapped `claude-code` hat under any other profile, and the profile name/`metered` for a `pi` hat under a `claude-code` profile. A job.yaml without the key -- every run started before 0.32.1 -- is never stamped. `GET /config` shows the effective value as `billing` |
| *(anything else)* | — | — | unknown keys are preserved on `JobConfig.extra`, never rejected, and never surfaced by `GET /config` (they may contain operator-supplied secret-shaped values) |

Task 006 retired the earlier per-strategy tier table (`JobConfig.STRATEGY_TIERS`)
entirely — see §4.1's "model resolution" paragraphs above for the current
per-hat mechanism and the migration that keeps an old job.yaml working.

**`model_tiers` sits beside `model_overrides`/`models`, one axis over.** Where
`model_overrides` names one `(model, thinking)` bundle per hat, `model_tiers`
names one bundle per `(hat, tier)` rung — the job.yaml surface for the pure
`tiers.resolve_bundle(hat, effective_tier, host_map) -> HatBundle` resolver
described in §4.7 to actually read something a job author wrote, rather than
only ever seeing every rung collapsed to `bundle_for`'s single per-hat answer.
The two tables are independent the same way `model_overrides` and
`thinking_overrides` are: a `model_tiers` leaf can rename a hat's `model`, its
`thinking`/`effort`, or both, but a hat with no `model_tiers` entry at all is
unaffected — it still resolves through `model_overrides`/`model` exactly as it
did before task 008.

Seven fields also take an env override at engine load, so a run (or a test) can be
retuned without editing `job.yaml`: `RALPHD_API_TOKEN`,
`RALPHD_INFRA_STARTUP_TIMEOUT`, `RALPHD_INFRA_RETRY_BACKOFF_S` (comma-separated
seconds), `RALPHD_INFRA_RETRY_BACKOFF_MAX_S`, `RALPHD_INFRA_RETRY_MAX`,
`RALPHD_INFRA_OUTAGE_BUDGET_S` and `RALPHD_PRICING` (JSON of the same shape as
`pricing:`; invalid JSON logs a warning and is ignored).

**Precedence, stated once.** For every scalar `start` can set:

1. an explicit flag on `ralphctl start`;
2. the `--template`'s `job.yaml` value (§6.7);
3. the registry default in `<registry>/config.yaml` — only for the eleven keys
   that have one (`ralphctl config set`): the three image supply keys `image`,
   `base_image` and `dockerfile`, plus `on_complete`, `network`, `auto_resume`,
   `default_llm_profile` (the fallback for `--llm`), `price_strategy`, `model`,
   `thinking` (#52) and `input_timeout_min` (v0.36 E.1, written to job.yaml
   as `input_timeout_min`, started with `--input-timeout`). A named LLM profile may itself carry `model`/
   `price_strategy`, and a registry-wide value beats it: a profile answers
   *where do I route*;
4. the hardcoded default in `ralphctl` (`_TEMPLATE_SCALAR_FIELDS`).

The winner is written into `job.yaml`, and **only non-null keys are written** — an
absent key means the engine's own `JobConfig` default applies, so every default
lives in `engine/config.py` alone and is never duplicated host-side. Inside the
container, `job.yaml` loses to the `RALPHD_*` overrides above and to nothing else.
Two edits happen after the fact: `ralphctl resume --iterations +N` rewrites
`job.yaml` on the host before the new container starts, while `ralphctl budget
<run-id> +N` changes only the **live** engine's counter and status.json —
`/config/job.yaml` is a read-only mount, so the engine cannot rewrite it there.
That live change still persists across a resume, because a fresh container's
own startup seeds its budget from `max(status.json's iterationsBudget,
job.yaml's iterations)` (§9.2, task 010, #51); `resume --iterations +N` is only
needed to add *more* on top of that effective number, not merely to keep it.

`GET /config` reports the effective view — budgets, flags, model block, `billing`, resolved
pricing table — and deliberately excludes `api_token` and `extra`.

### 6.3 Workspaces

`--workspace` decides what code the agent sees, and there are three shapes.

| form | mount | recorded in `host.json` | container env |
|---|---|---|---|
| none | `/workspace` is the image's own directory: container-local, gone with the container | — | — |
| `--workspace DIR` (one, unnamed) | `DIR` → `/workspace` | `workspace: <host path>` | — |
| `--workspace DIR:NAME` (repeatable) | each `DIR` → `/workspace/<NAME>` | `workspaces: {NAME: <host path>}` | `RALPHD_WORKSPACES=<names, comma-separated>` |

A name must match `[A-Za-z0-9_.-]+`; the spec is split on the **last** colon, so
`~/src/api:api` works and a path containing a colon is left alone. A single
*named* workspace is legal; but as soon as there are two or more entries,
**every** one needs a name (exit `2` otherwise) — there is no "first at the root,
the rest named" mode, because then the agent could not tell which repo is which
from a directory listing. It never has to guess:
`LoopSupervisor._workspace_note()` puts the mounted set — one line, or a
name→path list — into every phase prompt's job-context block.

Multi-workspace exists for the unit of work that spans repositories which must
change together: an API and its client, a library and its consumer, a spec repo
and the implementation it governs. One job per repo cannot make that change,
because neither job can see the other's tree or run the cross-repo test.

Two consequences worth designing for. With `--allow-docker`, sibling containers
run on the *host* daemon, so their `-v` sources must be host paths: `ralphctl`
injects `RALPHD_HOST_WORKSPACE` for the single case and `RALPHD_HOST_WORKSPACES`
(a JSON name→path object) for the multi case, and the prompt lists them per name.
And `ralphctl resume` remounts from `host.json` verbatim, so a resumed run never
needs `--workspace` repeated — nor can it be quietly pointed somewhere else.

### 6.4 Prompts

One prompt file per phase ships in the image (`src/ralphd/prompts/`:
`planning.md`, `worker.md`, `review.md`, `task-verify.md`, `reflect.md`;
`RALPHD_PROMPTS_DIR` relocates the builtin set). Each iteration composes its
prompt fresh, in `LoopSupervisor.build_prompt()`:

1. the phase's prompt text, resolved overlay → `/config/prompts/<name>.md` →
   builtin (`prompt_text()`, evaluated per iteration, so an override never
   requires a restart);
2. in worker, task-verify and steer prompts only, the `## The big picture: PRD
   brief` section (§4.8), when a brief exists for the PRD's current content;
3. a `## Job context` block: run state directory, the workspace note (§6.3), and
   the paths of the PRD, `tasks.json`, the handoff notes and the artifacts dir;
4. a `## Docker siblings` section, only when `--allow-docker` set the
   `RALPHD_HOST_*` vars — the host-path rule, the two labels every sibling must
   carry (`ralphd.run=<run-id>` **and** `ralphd.role=sibling`), and why a cleanup
   sweep must filter on both;
5. a `## Credentials` section, only when `~/.creds/*.env` is non-empty (§7.4);
6. pending operator steering — as a MUST-take-priority block in phases that may
   consume it, or as an explicitly read-only "not for this phase" note in
   review/verify, so a non-actionable phase cannot swallow it;
7. a `## Recent operator messages (read-only context)` echo — the most recent
   operator messages of the run (up to `STEERING_ECHO_MAX_MESSAGES`, each body
   capped at `STEERING_ECHO_MAX_BODY_CHARS` with a pointer to the file),
   **whatever the phase and whatever each message's state**, including messages
   already settled. It carries no consumption semantics: building a prompt never
   consumes or settles anything, `applied (settled)` is only the harness fact
   that some hat processed the message and never a claim that the tasks it
   produced are `done` (`tasks.json` is the single source of truth for that),
   and presence in the list is not permission to act — whether the reading hat
   may act on a still-pending message is what item 6 says;
8. the phase's own `extra` (the task under verification, the review findings, and
   so on).

The composed text is written to `<run-dir>/iterations/<n>/prompt.md`, so the
exact prompt of any iteration is recoverable after the fact.

Overrides come from two places. An operator-provided file at
`<config-dir>/prompts/<name>.md` reports as source `mounted`; a runtime
`ralphctl prompts <run-id> set <phase> <file>` uploads the raw text into the
overlay and reports as `api`. `ralphctl prompts <run-id> ls` shows the effective
source per phase (`builtin` / `mounted` / `api`). The CRUD set is the four
loop phases (`planning`, `worker`, `review`, `task-verify`); `reflect` (and the
PRD brief's summariser prompt `prd_brief`, §4.8) has a builtin prompt and
resolves through the same order, but is not accepted by the CRUD route. An override takes effect the next time that phase builds a prompt and
is never retroactive to an in-flight iteration.

**The `api` overlay is a host-only surface under requirement A's split
(#62, §13.3).** `PUT /config/prompts/{name}` (and every other `/config`
mutation) is one of the routes `control_token` gates unconditionally, and
`PiRunner` strips `RALPHD_CONTROL_TOKEN` from every spawned iteration's own
environment (task 003) — so no phase's agent process can ever construct the
header that would let it call this route from inside the job container itself.
In practice the `api` overlay is set exactly the way `ralphctl prompts <run-id>
set` implies: from the host, by an operator who holds the token `ralphctl
start`/`resume` provisioned. This is the same shape as `PUT /config/skills`,
`PUT /config/creds` and `PUT /config/llm` — every writer of the config overlay
is reachable only from outside the container the phase it configures runs in.

### 6.5 Skills

A skill is a directory containing `SKILL.md`. They are supplied per job and
explicitly — `ralphctl start --skills <dir>`, repeatable. There is deliberately
no "forward all host skills" mode: the operator picks exactly what a job needs.

`--skills` accepts either one skill directory (it has a `SKILL.md`) or a
directory of skills (every immediate child has one), in which case it expands to
the children; anything else is a usage error naming the path. Each is **copied**
into `<config-dir>/skills/<name>` at start, so later edits on the host cannot
change what a running job sees.

Inside the container the engine — not the entrypoint script — owns placement:
`engine/skills.py:place_skills()` runs at startup and again after every API
mutation, rebuilding `~/.pi/agent/skills/` from scratch each time as symlinks into
the effective sources. Two sources feed it, `mounted` (`/config/skills/<name>`)
and `api` (`<overlay>/skills/<name>`, always winning a name collision), with
`<overlay>/skills-deleted/<name>` tombstones so a deleted mounted skill is not
resurrected on the next rebuild. That the rebuild is cheap and idempotent is what
makes runtime CRUD possible without a container restart: `ralphctl skills <run-id>
ls | get <name> <dest> | add <dir> | rm <name>` (tar bodies over the API) is live
for the very next iteration.

Skills are advertised to the agent by pi's own discovery of `~/.pi/agent/skills/`,
not by the job-context block — which is why a skill's `SKILL.md` front matter
(`name`, `description`) is what decides whether it gets used.

A hat on the `claude-code` harness gets the same skills. Before it spawns the
wrapper, `ClaudeCodeRunner` calls `skills.link_skills()`, which links every
effective skill into that call's own `CLAUDE_CONFIG_DIR/skills/<name>` as an
absolute symlink to the source `place_skills()` uses (`telegram-notify` to its
materialised copy), and then runs `verify_placement_and_report()` with that
directory as an extra target: a name is verified only when it resolves under
`~/.pi/agent/skills/` and under the iteration's config dir, and otherwise lands
in `skills.placement.lost`. Claude Code runs with no setting sources and without
its `Skill` tool, so it does not discover that directory itself. The wrapper puts
a skills index (each skill's name, front-matter `description` and absolute
`SKILL.md` path) in the system prompt, and the agent reads a skill with `Read`,
the way pi's agent does.

The wrapper also keeps Claude Code's own bundled skills (`deep-research`,
`code-review`, `schedule`, ...) away from the agent. It passes the SDK's
`skills=[]`, the documented way to suppress every skill from the listing, on
top of the missing `Skill` tool: with that tool not offered the bundled skills
never reach the model's request, and `skills=[]` keeps that true if the tool is
ever added. The CLI's `init` event still lists them by name; that is
informational and costs no prompt tokens.

The same wrapper strips the routing a `claude-code` hat must not inherit. Its
own `os.environ` loses `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`,
`ANTHROPIC_BASE_URL`, `AWS_BEARER_TOKEN_BEDROCK`, every `ANTHROPIC_BEDROCK_*`
and `ANTHROPIC_VERTEX_*` variable and every `CLAUDE_CODE_*` except
`CLAUDE_CODE_OAUTH_TOKEN` (which covers `CLAUDE_CODE_USE_BEDROCK` and
`CLAUDE_CODE_USE_VERTEX`), plus the routing the 2.1.330 CLI added: every
`ANTHROPIC_FOUNDRY_*`, `ANTHROPIC_AWS_*` and `ANTHROPIC_GOOGLE_CLOUD_*`
variable, `ANTHROPIC_IDENTITY_TOKEN`, `ANTHROPIC_IDENTITY_TOKEN_FILE`,
`ANTHROPIC_FEDERATION_RULE_ID`, `ANTHROPIC_SERVICE_ACCOUNT_ID`,
`ANTHROPIC_PROFILE`, `ANTHROPIC_CONFIG_DIR` and `ANTHROPIC_UNIX_SOCKET`
(the `codex` wrapper strips the same set), after every merge: the container env, the profile's
`env:`, forwarded env and a mid-run `PUT /config/llm`. A `claude-code` hat
therefore always talks to `api.anthropic.com` with `CLAUDE_CODE_OAUTH_TOKEN`,
whatever a gateway profile sets. A `pi` hat keeps all of those variables, so a
profile that carries both a gateway and the OAuth token (`aigw-claude`) serves
both harnesses at once. The wrapper logs the removed names, never values, to
its `stderr.log`.
`examples/skills/toolchain-sibling/` is the shipped example: a description written
to fire on a missing-toolchain situation, plus a copy-pasteable `run.sh`.

### 6.6 Environment wiring

Three `start` flags put environment variables into the container, applied in this
order — so a later duplicate name wins, exactly as `docker run -e` semantics
dictate:

| flag | resolution | typical use |
|---|---|---|
| `--forward-env NAME` \| `PREFIX_*` | read from the host env at `start`; an exact name that is unset prints a warning and forwards nothing; a trailing-`*` pattern forwards every matching var | non-standard credentials and endpoint overrides |
| `--llm-env KEY=VAL` | literal, layered on top of the `--llm` profile | one-off endpoint/key tweak |
| `--env KEY=VAL` | literal | anything the job itself needs |

All three exist rather than a longer built-in allowlist because of one design rule:
**no environment-specific variable is ever baked into ralphd code.** `--llm host`
forwards exactly ten standard, vendor-documented names (`ANTHROPIC_API_KEY`,
`OPENAI_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `AWS_REGION`,
`AWS_DEFAULT_REGION`, `AWS_PROFILE`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`,
`AWS_SESSION_TOKEN`) and nothing else; everything past that — gateway bearer
tokens, endpoint overrides, SDK knobs — is the operator's business, per job.

**Forward related variables together.** A bearer token whose endpoint-override
variable is left behind gets sent to the vendor's real endpoint and rejected (the
observed failure: `AccessDeniedException: Invalid API Key format`). A prefix glob
(`--forward-env 'AWS_*'`) is the safe way to keep a family intact.

Everything resolved at `start` is persisted per run, so a `resume` reproduces it
byte-for-byte whatever the resuming shell happens to hold:

| file (in the config dir) | contents | mode |
|---|---|---|
| `llm-wiring.json` | `{mode, env, mounts, headers}` from the `--llm` resolution — `host`'s forwarded vars and `~/.aws` mount, or a named profile's fully-resolved `env:`/`mounts:` including `${env:}`/`${file:}`/`${cmd:}` results; `headers` (task 045, #177) is the resolved `--llm-header` name -> value map applied to every provider's `headers:` (absent/empty when no `--llm-header` was ever resolved for this run) | `0600` |
| `env-wiring.json` | `{extra_env: [...]}` — the resolved `name=value` pairs from the three flags above, in the exact order applied | `0600` |
| `auto-resume.json` | `{auto_resume: bool}` — a host-side setting, never passed into the container | plain |

`resume` replays `llm-wiring.json`'s env and mounts first, then
`env-wiring.json`'s pairs, matching `start`'s own precedence. `resume
--llm-header` (task 045) is the one flag among these three files that DOES
take a live override on resume: it merges its resolved specs over the
persisted `headers` map (a same-named header wins, others are kept),
re-merges the result into `<config-dir>/pi/models.json` and re-writes
`llm-wiring.json`'s `headers` field, so a LATER resume with no flag replays
the overridden value, not the original `start`'s. A run whose config dir
has no such file resumes with nothing extra and no error. Neither secret file
is under the run dir (host-visible history) and neither is returned by any HTTP
route — the same at-rest pattern as `<config-dir>/pi/models.json` and
`<run-dir>/.api-token`.

**`ralphctl repair <run-id> --env KEY=VAL`** is the sanctioned editor for
`env-wiring.json` — the alternative being a hand-edit of a `0600` JSON file, done
live, when a resumed run comes up with no LLM credentials at all. It replaces an
existing key in place (preserving key order), appends a new one, keeps the mode,
and never echoes the value: stdout, `--json` (`{"runId", "action": "env",
"keys"}`) and the `type: repair` audit line in `events.jsonl` carry key **names**
only. A malformed argument (no `=`) exits `2` with nothing written; a run whose
container is still alive is refused with exit `5`, since a live engine owns that
run. The next `resume` carries the value in like any other recorded wiring.

Mid-run, the container's LLM environment is rotated through `PUT /config/llm`
instead: the `env` object *replaces* the whole override set, written to
`<overlay>/llm/env.json` (`0600`) and re-read by `engine/llm.py:current_env()`
before every iteration, while an optional `pi` fragment is deep-merged into
`~/.pi/agent/models.json` immediately, so rotating one provider's key does not
wipe out the rest of what a profile placed there. Neither destination is
host-visible.

### 6.7 Templates

A job template is a directory `<registry>/templates/<name>/` that bundles the
recurring parts of a `start` invocation:

```
templates/<name>/
├── job.yaml      # scalar job defaults (below)
├── prd.md        # PRD skeleton, used when --prd is omitted
├── creds/        # default --creds directory (same env-file convention)
└── <skill-dir>/  # default skill(s), named in job.yaml's `skills:` list
```

`start --template <name>` fills in every flag the caller left unset. The template's
`job.yaml` may set `iterations`, `max_approaches`, `vigilant`, `reflect`,
`input_timeout` (minutes, §4.5; written to job.yaml as `input_timeout_min`),
`operator_input_needed_pause` (§10.2, PRD v0.23 requirement A.1, #224, task
014 -- ON by default, unlike `peer_plan_review`/`peer_verdict_gate` below,
which have no template-level default of their own),
`on_complete`, `on_complete_cmd`, `timeout` and `iteration_timeout` (both in
**minutes**, defaults `480` and `45`), `llm`, `model`,
`thinking`, `price_strategy`, `notifier_url` (§10.2, PRD v0.20.2 requirement
B.2 — no `ralphctl config` registry level for this one: an endpoint is one
operator's channel for one job), `review_clone_protocol` (§10.2, #208 — the
judging hats' disposable-clone identity protocol; no registry level either,
since the path is a property of one product's repository), `network` and
`auto_resume`, plus `route_task_selection` (#278 B.5, task 003 -- ON by
default; `ralphctl start --no-route-tasks` is the CLI-flag opt-out, same
shape as `operator_input_needed_pause`'s own disable flag above), plus
`prd_brief` (v0.40.2, §4.8 -- ON by default; `ralphctl start
--no-prd-brief` is the CLI-flag opt-out, the same shape), plus
`dead_end` (v0.41 A, §4.6 -- `resolve` by default, `pause` the opt-out;
`ralphctl start --dead-end` is the flag, a template's `dead_end:` key the
middle layer, and the layer that set it is recorded as `dead_end_source`), plus the
three image supply keys `image`, `base_image` and
`dockerfile` (settled as one unit, §3.2), plus three
path-valued keys resolved relative to the template directory: `skills` (a list of
directory names), `creds` (one directory name, default `creds`:
a template's `creds/` directory is copied whenever it exists and no `creds`
name or `--creds` flag says otherwise, `job.yaml` or not) and `prd` (a filename, default
`prd.md`). Task 006 retired `model_strategy`/`fast_model` from this list — a
template's own `job.yaml` may still literally carry either (they translate at
engine load time like any other job.yaml, §4.1), but `start` no longer copies
them down field-by-field.

`job.yaml` may also set `llm_header` (task 045, #177): a list of
`--llm-header`-shaped strings (`Name: value`/`Name=value`) supplying default
headers for the run's resolved pi config. Unlike every scalar key above, an
explicit `--llm-header` flag does not wholesale-replace the template's list —
it is appended AFTER the template's own specs, so a later spec for the same
name wins (`resolve_header_specs`'s existing rule): flag > template > the
profile's own `pi.providers.<p>.headers:`. There is no registry-wide
`llm_header` level.

Every one of those has a corresponding `start` flag, and the flag always wins
(§6.2's chain, with `llm_header`'s own precedence rule above). `--skills` and
`--creds` override **wholesale**, not by merge — a
template's set and an explicit one never mix. An unknown `--template` exits `3`
naming the path it looked for; a `job.yaml` that is not a mapping exits `2`; a
template with no `job.yaml` contributes only its `prd.md`/`creds/`/skill
directories, and every scalar falls back down the chain.

---

## 7. LLM profiles

ralphd delegates all model access to `pi`, so any provider pi supports is usable.
The CLI's only job is to get the right **env vars, files and pi config
fragments** into the container; that bundle, named and reusable, is an LLM
profile. Profiles live at `<registry>/llm-profiles/<name>.yaml` and are selected
with `start --llm <name>` (falling back to the registry's
`default_llm_profile`, then to the built-in `host`).

A profile is resolved **once, on the host, at container start**. Secrets travel
as container env and mounted files; nothing profile-derived is ever written into
the run dir, an event, a transcript, or the image.

### 7.1 Profile format

```yaml
description: what this points at
model: provider/model-id             # default model for jobs using this profile
fast_model: provider/cheap-model-id  # profile's own second model ref (task 006:
                                      # no longer forwarded into job.yaml by
                                      # `start` -- see the key table below)
env:                                 # env vars set in the container
  SOME_API_KEY: "literal-value"
  OTHER_KEY: ${env:HOST_VAR}              # from the host env at start time
  THIRD_KEY: ${file:~/.config/thing/key}  # from a host file (stripped)
  FOURTH_KEY: ${cmd:pass show thing/key}  # from a command's stdout (stripped)
mounts:                              # host:container[:ro], host side ~-expanded
  - ~/.aws:/home/agent/.aws:ro
pi:                                  # pi provider config for this container
  providers:
    my-gateway:
      baseUrl: https://gw.example.com/api/v1
      api: openai-completions        # or anthropic-messages
      apiKey: ${env:GW_API_KEY}      # resolved against `env:` above
      models: [{id: some-model}]
billing:                             # optional (#298): who pays, literal values
  payer: AIGW gateway                # free-text label; default the profile name
  basis: chargeback                  # metered|subscription|chargeback|free
```

| key | type | meaning |
|---|---|---|
| `description` | string | free text, shown by `ralphctl llm show` |
| `model` | string | default model ref for a job started with this profile; an explicit `--model` beats it, and so does a template/registry value (#52) |
| `fast_model` | string | the profile's own second model ref; carried through by `ralphctl llm show`/`resolve_profile()` but, since task 006 retired job.yaml's `fast_model` key, no longer forwarded into a started job's job.yaml |
| `price_strategy` | string | which built-in rate table may derive a cost for this profile's routes (§8.6); one of `PRICE_STRATEGIES`, validated at resolve time so a typo is a `ProfileError` rather than a silent `none`. `--price-strategy` and a template/registry value beat it |
| `harness` | string | the agent harness every hat of a job started with this profile runs on, one of `HARNESSES` (`pi`, `claude-code` or `codex`; `pi` when absent); validated at resolve time so a typo is a `ProfileError`. The registry's, the template's and the `--harness-for` per-hat values beat it (§6.2) |
| `billing` | mapping | who pays for this profile's tokens (#298): `payer` (free-text label, literal -- never resolved, never masked; default the profile name) and `basis` (one of `BILLING_BASES`: `metered`, `subscription`, `chargeback`, `free`, case-insensitive; default `metered`, and always `subscription` under `harness: claude-code` -- any other basis there is a `ProfileError` -- unless the profile's default `model` is a key of its `anthropic_compatible` `models`, which bills that block's basis (the default, and the only one accepted; E.6); under `harness: codex` the default is `metered` and `subscription` is a `ProfileError`, because codex is not in `HARNESS_FORCED_BASIS` and a codex hat bills `metered`). `resolve_profile()` always returns it as `{payer, basis}`; `start` inlines it into job.yaml's `billing` (§6.2) |
| `builtin_providers` | list of strings | provider keys pi serves without a `models.json` entry (for example `anthropic`); the route check (§3.1) accepts a `pi` rung whose provider key is listed. Persisted in `llm-wiring.json` as `builtinProviders` and replayed by `resume`; a profile that sets only this key still writes the file |
| `pi.providers.<name>.wire`, `.base_url_env`, `.token_env`, or the same three keys under the profile's own top-level `providers.<name>` | strings | a provider's declared wire (`openai-responses`) and the names of the variables holding its endpoint and token (E.3). Validated at resolve time (valid variable names, the two differ, none reserved by ralphd: `RALPHD_*`, `PATH`, `HOME`, `CLAUDE_CODE_OAUTH_TOKEN` and the like), removed from the `models.json` pi reads, persisted in `llm-wiring.json` as `providers` (`wire`, `baseUrlEnv`, `tokenEnv`) and replayed by `resume`, including `resume --llm-header`; the route check, `JobConfig.bundle_for`, the codex harness and `llm test` read them. Either spelling is a supported YAML input and both resolve through the one path (so the route check, `llm test` and `start`/`resume` treat them alike): a provider named in both has the union of its keys and a key set to two different values is a `ProfileError`; a top-level `providers.<name>` block that declares any of the three carries nothing else (pi's own settings stay under `pi.providers`), and anything else under `providers:` (a block that declares none of the three, a non-mapping block, or a `providers:` value that is not a mapping) is ignored unread as in 0.42: its `${env:}`/`${file:}`/`${cmd:}` references are never resolved, so they cannot fail the profile, and a `${cmd:}` there never runs |
| `provider_decls` | mapping | NOT a YAML input (a `provider_decls:` key in a profile is never read): the name of the mapping `resolve_profile` returns after validating the declarations of `pi.providers.<name>` and `providers.<name>` (above), `{provider: {wire, baseUrlEnv, tokenEnv}}` (present keys only; `wire` is `openai-responses`, the two names are environment variable names); `{}` when no provider block declares one. `start` persists it unchanged in `llm-wiring.json` as `providers` (the same `wire`, `baseUrlEnv`, `tokenEnv` keys), and the engine loads it into `JobConfig.provider_decls` from there |
| `models.<ref>.effort_map` | mapping | per-model effort remap (E.5): ralphd's thinking levels (`THINKING_LEVELS`: `off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`) to the strings the model's provider accepts (non-empty strings; a key that is no level, or an empty or non-mapping map, is a `ProfileError`). Persisted in `llm-wiring.json` as `models` (`{ref: {effortMap}}`) and replayed by `resume`. At dispatch the map of the model the hat actually runs on (after tier, hat and job resolution, a tier's own model and `tiers.lower_bundle`) wins over the harness's own level for a level it maps: the string becomes pi's `--thinking` argument, claude-code's `effort` option, or codex's `model_reasoning_effort`; an unmapped level and a model with no map behave as before (`CODEX_EFFORT_TABLE`, `EFFORT_TABLE`, pi's own level). An entry without `effort_map` declares nothing |
| `model_settings` | mapping | NOT a YAML input (a `model_settings:` key in a profile is never read): the name of the mapping `resolve_profile` returns after validating the profile's `models.<ref>.effort_map` entries (above), `{ref: {effortMap: {level: string}}}`; `{}` when no entry declares one. `start` persists it unchanged in `llm-wiring.json` as `models` |
| `anthropic_compatible` | mapping | optional opt-in for `claude-code` hats to an Anthropic-compatible endpoint (E.6): `base_url_env` and `token_env` (names of the variables holding the endpoint and its bearer token: valid, different, not reserved by ralphd, not a provider block's own names), `billing` (`metered` or `chargeback`) and `models` (a non-empty map of ralphd model ref to the endpoint's model name); all four are required and nothing else is allowed, so an invalid block is a `ProfileError`. Persisted in `llm-wiring.json` as `anthropicCompatible` (`baseUrlEnv`, `tokenEnv`, `billing`, `models`), replayed by `resume`, and loaded into `JobConfig.anthropic_compatible`. Routing is by model: a `claude-code` hat whose resolved model ref (after tier resolution) is a key of `models` gets `ANTHROPIC_BASE_URL` and `ANTHROPIC_AUTH_TOKEN` from the two variables and the endpoint's model name, never `CLAUDE_CODE_OAUTH_TOKEN`; every other `claude-code` hat, an unmapped `anthropic/*` ref included, keeps the subscription env. The route check accepts mapped refs (and still refuses any other non-`anthropic/*` ref), and an unset endpoint or token variable refuses `start`, `llm test` and the dispatch (`claude_code_endpoint_not_configured`, the `cc-endpoint` refusal) without ever falling back to the subscription. The token is redacted whatever its variable is called and stays out of every other child's env. Billing is decided per hat and model (E.6): an opted-in hat is stamped (`LoopSupervisor._stamp_billing`, iterations and side calls alike) with the profile's payer and the block's basis and is metered, not a subscription call (`ClaudeCodeRunner._account_cost`): the SDK's `total_cost_usd` is counted in none of `costUSD`, `costDerivedUSD` and `listEquivalentUSD`, the cost is derived once from the operator's `pricing:` rate for the ralphd ref (never the endpoint's model name) or recorded unknown, usage carries the provider of the ralphd ref (`Normaliser`), a hat with any tier rung on the subscription stays potentially notional (`notional_hats`), and the call neither feeds nor is held by `_rate_limit_preempt_report` |
| `env` | mapping | env vars for the container. Entries resolve top to bottom and each one joins the resolution environment, so a later entry — and `mounts`/`pi` — may reference an earlier one |
| `mounts` | list | `host:container[:ro]` specs added to `docker run`; the host side is `~`-expanded |
| `pi` | mapping | written to `<config-dir>/pi/models.json` (`0600`) and copied to `~/.pi/agent/` by the entrypoint |

Three reference forms are supported, and only as a **whole** value: `${env:NAME}`
(the host environment layered with the profile's own already-resolved `env:`),
`${file:PATH}` (read, `~`-expanded, stripped), and `${cmd:...}` (run through
`bash -lc`, stdout stripped). Every reference is resolved even when the output
will be masked, so a broken one is always reported rather than hidden. Any failure
— missing profile file, non-mapping document, non-mapping `env:`/`pi:`, unset var,
unreadable file, nonzero command, unsupported `${kind:...}` — raises
`ProfileError` with a diagnostic naming the profile and the offending key.

`ralphctl llm profiles` lists the two built-ins first, then every `<name>.yaml` in
the directory. `ralphctl llm show <name>` prints the fully resolved profile with
every `env` value masked as `***REDACTED***`, and every `pi` field that came from
a reference masked too — literal `pi` fields such as `baseUrl` and the model ids
stay visible, because the resolved *shape* is what diagnosis needs. Mount paths
are never masked.

### 7.2 Built-in profiles

Two names always work with no file at all, and neither can fail to resolve.

**`host`** (the default) forwards the host's existing LLM setup:

1. copies `~/.pi/agent/settings.json`, `models.json` and `auth.json` (whichever
   exist) into `<config-dir>/pi/`, which the entrypoint copies to `~/.pi/agent/`
   inside the container;
2. **resolves `!command` apiKey references.** pi supports `apiKey: "!some-command
   args"`, shelling out per request — such helpers exist on the host, not in the
   container, so `ralphctl start` runs them host-side and writes the literal value
   into the copied `models.json` (`0600`, in the config dir, never the run dir).
   An unresolvable helper is a warning, not a failure. The trade is that the value
   is frozen at start time: on a long job with short-lived tokens, rotate mid-run
   through `PUT /config/llm`;
3. forwards the ten standard credential env vars listed in §6.6, when set;
4. mounts `~/.aws` read-only if it exists.

`host` sets no `model`, so pi's own default applies unless `--model`
says otherwise. Anything beyond step 3 needs an explicit `--forward-env`, and a
recurring set of those flags is the signal to promote them into a named profile.

**`none`** injects nothing at all: no pi config, no env, no mounts. The operator
supplies everything through `--llm-env`/`--env`/mounts. For fully custom setups,
and for isolating a wiring problem.

### 7.3 Bedrock and gateway profiles

Two example profiles ship in `examples/llm-profiles/`. They exist because they
prove the two mechanisms every other setup is a variation of — an SDK credential
chain, and a bearer-token endpoint. **The engine has no code specific to
either**; they are plain profiles.

```yaml
# examples/llm-profiles/bedrock.yaml — SDK credential chain
description: AWS Bedrock, auth via host AWS CLI credentials/SSO
model: amazon-bedrock/anthropic.claude-opus-5
env:
  AWS_REGION: ${env:AWS_REGION}
  AWS_PROFILE: ${env:AWS_PROFILE}    # optional; omit to use the default chain
mounts:
  - ~/.aws:/home/agent/.aws:ro
```

pi's Bedrock provider uses the standard AWS SDK credential chain, so mounting
`~/.aws` (config plus the SSO/credential cache) and setting the region is enough —
static keys, SSO sessions and assumed roles all work. An SSO session that expires
mid-run surfaces as iteration failures and is fixable live.

```yaml
# examples/llm-profiles/gateway.yaml — endpoint + rotating key
description: any bearer-token gateway exposing an Anthropic- or OpenAI-style API
model: my-gateway/big-model
fast_model: my-gateway/small-model
env:
  GW_API_KEY: ${cmd:aws secretsmanager get-secret-value --secret-id my-gw-key
               --query SecretString --output text}
pi:
  providers:
    my-gateway:
      baseUrl: https://my-gateway.example.com/api/v1
      api: anthropic-messages          # or openai-completions
      apiKey: ${env:GW_API_KEY}
      models: [{id: big-model}, {id: small-model}]
```

This is the shape for a corporate AI gateway: point `baseUrl` at it, declare
which wire API it speaks, and list the model ids it fronts. The key is never a
literal in the file — `${cmd:...}` keeps the profile safe to commit and share.

**Gateway routes are commonly unpriced.** A gateway's model ids are local to it —
`aigw-openai/gpt-5` is a route name, not a catalogue entry — so such a gateway
bills plenty of tokens while reporting no cost block at all, and ralphd records
that as *unknown* rather than `$0`. `job.yaml`'s optional `pricing:` map (§6.2)
is the answer: it supplies rates in USD per **million** tokens, keyed like the
usage counters, plus a one-hop `aliases:` table that rewrites gateway ids onto
the priced ones with a trailing `*` preserving the tail:

```yaml
pricing:
  aliases:
    "aigw-openai/*": "openai/*"
    eu.anthropic.claude-opus-5: anthropic/claude-opus-5
  models:
    "openai/gpt-5": {input: 1.25, output: 10.0, cacheRead: 0.125}
    "anthropic/*":  {input: 3.0, output: 15.0}          # family default
```

The map is consulted **only** when the provider quoted nothing, and what it
produces is published separately as `costDerivedUSD` — never merged into
`costUSD`, so "the provider quoted this" and "a local rate table computed this"
stay distinguishable. With no map, unpriced traffic stays unknown rather than
becoming a guess.

### 7.4 Credentials

Model access is a profile's job; everything *else* the job needs to authenticate
against — git hosts, CI, issue trackers, artifact stores — goes through the
credentials convention, which is deliberately not part of a profile.

**One `<name>.env` file per credential set**, all in one directory:

```
creds/
├── github.env        # GITHUB_TOKEN=…
├── jenkins.env       # JENKINS_URL=… JENKINS_USER=… JENKINS_TOKEN=…
└── sonarqube.env     # SONAR_TOKEN=…
```

`start --creds <dir>` copies `*.env` and `*.vars` (below) plus four recognized
extras (`gitconfig`, `git-credentials`, `netrc`, an executable `setup.sh`) and an
`ssh/` subdirectory into `<config-dir>/creds/`. Anything else in the directory is
not copied, and is never dropped silently: `_copy_creds` names every skipped file
and directory on stderr (``--creds: ignored `foo.txt` (not `*.env`, `*.vars` or a
recognized extra)``), and `ralphctl doctor` reports the same, report-only
(`credsSkipped`), for the registry's default creds directory (`<registry>/creds`)
and for every template's creds directory.

**Non-secret companion: `<name>.vars`.** Every value in a `.env` is a secret to
the scrubber, so a server URL or a user name kept there is masked. A
`<name>.vars` file (`KEY=value` lines) is handled everywhere a `.env` is — copied
by `--creds` and from a template's `creds/`, placed by the engine at
`~/.creds/<name>.vars` (`0600`) and rebuilt on every placement so a delete takes
effect — except by the scrubber: `config_dir_secrets` never reads `*.vars`
values. Name-based masking (`*TOKEN*`, `*KEY*`, `*SECRET*`, `*PASSWORD*`) still
applies to the variable names in one. A `.env` can source
`~/.creds/<name>.vars`.

Placement inside the container is the **engine's** job
(`engine/creds.py:place_creds()`, at startup and after every mutation), not the
entrypoint shell's — so secret handling stays inside the one process that already
promises never to write a value to `/run`, `events.jsonl` or stdout, and logs file
*names* only. It writes `~/.creds/<name>.env` at mode `0600`, rebuilding that
directory on every call so a delete actually removes a file; `gitconfig` →
`~/.gitconfig`; `git-credentials` → `~/.git-credentials` (`0600`) plus `git config
--global credential.helper store`; `netrc` → `~/.netrc` (`0600`); `ssh/` →
`~/.ssh` (`0700` dirs, `0600` files); and an executable `setup.sh` is run once,
from `$HOME`, before the first iteration — the escape hatch for anything the
convention does not cover.

**The inventory is advertised, the values are not.** When `~/.creds/*.env` is
non-empty, every phase prompt gets a `## Credentials` section listing the file
names — read fresh each iteration, so runtime CRUD shows up immediately — plus
the usage rule and the prohibition that makes it hold:

- source only what you need, where you need it:
  `set -a; . ~/.creds/<name>.env; set +a`;
- never print, `cat`, `echo` or otherwise dump a credential file, and never paste a
  value into a command's arguments (a URL query string, a `--token` flag, an inline
  `Authorization:` header) — **every tool call's arguments and stdout are recorded
  verbatim in the run's transcript**, which is host-visible and permanent, so
  either mistake persists the secret outside its file;
- refer to credentials only as `$VARNAME` after sourcing, letting the tool read its
  own environment — which also rules out token-bearing git remote URLs
  (`https://<token>@host/…`, leaked by `git remote -v` and `.git/config`) in favour
  of the credential helper.

Values are never auto-exported into the engine's or the agent's environment: a
credential is visible only to a command that sources its file. Nothing
credential-shaped is baked into the image, and nothing from the creds directory is
copied into the run dir or logged. The engine's mechanical redaction
(`engine/redact.py`) scrubs known values out of transcripts as a safety net; the
prompt rule is the actual mechanism, and the net exists because the rule has been
violated in practice.

Runtime CRUD mirrors skills: `ralphctl creds <run-id> ls | get <name> | add
<file>.env | rm <name>`. `ls` reports name, size and mtime, never values; `add`
takes a `*.env` file (its stem is the credential name) and lands it at
`~/.creds/<name>.env` immediately, no restart, reflected in the next iteration's
prompt. `--kind env|vars` (the API's `kind` query parameter on `PUT`/`DELETE`/`GET
/config/creds`) selects a secret `.env` (default) or a non-secret `<name>.vars`
entry, which `add` also infers from a `*.vars` file's suffix. `get` reads a value
back, which is deliberate: **holding the API bearer token is defined as
equivalent to holding the job's credentials.**

### 7.5 Verifying a profile

`ralphctl llm test <profile>` is the pre-flight check, and it never touches a run
dir — no registry entry is created, no run is started.

It runs in two stages. First it resolves the profile on the host exactly as `start`
does: exit `3` for an unknown name, exit `1` with the same diagnostic for an
unresolvable `${env:}`/`${file:}`/`${cmd:}` reference. The resolution covers the
env, the mounts, the profile's `pi:` fragment with its headers, `harness:` and
`builtin_providers:`. For `host` it stages the host's `~/.pi/agent` files as
`start --llm host` does, resolving `!command` apiKeys on the host. A `--template`'s
`llm_header:` list is merged into the pi config as on `start`. No resolved value is
printed, so this stage needs neither redaction nor docker.

Then, if resolution succeeded and `docker version` answers, it pings every
distinct (harness, model) pair the run would use:

- with no `--hats`, the one pair `(profile harness, --model or the profile's
  model)`;
- with `--hats`, every hat in `MODEL_HATS` and every configured `model_tiers`
  leaf, each on its hat's harness, merged as `start` merges them: the registry's
  `config.yaml` < the `--template`'s `job.yaml` (`model:`, `models:`,
  `model_tiers:`, `harnesses:`) < `--model`, `--model-for`, `--model-for-tier`
  and `--harness-for` on the same command line. Those three per-hat flags need
  `--hats` (exit `2` otherwise).

Before any ping and with or without `--no-ping`, the pairs go through the route
check `start` runs before iteration 1 (§4.7): with `--hats` the merged job goes
through `engine/llm.py:check_hat_routes`, and without it the one pair goes
through the same per-ref rules (`check_ref_route`, `check_declared_settings`),
with the profile's provider declarations, its `anthropic_compatible` block and
its env. A `claude-code` hat whose model or tier reference is neither
`anthropic/*` nor a key of the profile's `anthropic_compatible` `models` (E.6), a
`claude-code` hat on such a mapped reference whose block's `base_url_env` or
`token_env` the profile env does not set (`... routes to its endpoint, and X is
not set; it does not fall back to the subscription
(claude_code_endpoint_not_configured)`), a `codex` hat whose reference is not
an OpenAI-family route (the provider's declared `wire`, else `openai` in the
ref), and a `codex` hat whose provider declares a `base_url_env`/`token_env` the
profile env does not set exit `1` with `start`'s message, and no container runs.
A mapped reference with both of its block's variables set passes, whatever its
provider is spelled like.
The `pi` provider-key rule reads the staged `~/.pi/agent/models.json`, which
`llm test` stages only when it pings, so it is skipped.

Each pair goes through the same runner code path as an iteration, in a throwaway
container from the run image, as the agent uid:

```
docker run --rm -i --user 1000 --label ralphd.llm-test=<name> \
  [--network <net>] <resolved env> <resolved mounts> [-v <staging>:/config:ro] \
  <image> --llm-ping --harness <h> [--model <m>]
```

The command runs through the image's own entrypoint (`container/entrypoint.sh`), which
forwards its arguments to `ralphd-engine`.

`ralphd-engine --llm-ping` (`engine/llm_ping.py`) builds `PiRunner`,
`ClaudeCodeRunner` or `CodexRunner` over a scratch workspace, sends a one-line prompt and judges
the `IterationResult`, never the exit status. A pair passes when no error was
recorded, the call did not time out, the runner exited `0` and the reply text is
not blank. Otherwise its fault class comes from `faults.explain_fault` over the
same inputs the loop uses (§8.2): an in-band provider error that pi reports with
exit `0` fails the pair. The ping prints one JSON line, `{harness, model, ok,
faultClass, reason, message, exitCode}`, with the message scrubbed of every
secret-shaped value in the container's env; the host scrubs it again against the
profile's env values and the pi config's key and header values. A container that prints no verdict fails its
pair as `no-verdict`. When the runner exits non-zero without an error text of
its own, the message is `the runner exited N: <tail>`, where the tail is the
non-JSON lines of the ping transcript (where the runner merges the child's
stderr) and the `stderr.log` of the claude-code wrapper (`<stem>.claude-scratch/`) and of the codex wrapper (`<stem>.codex-scratch/`), whitespace collapsed,
scrubbed with `redact.scrub_text` and cut to its last `STDERR_TAIL_LIMIT` (300)
characters. The class is unchanged: a `getaddrinfo ENOTFOUND` exit is still
`infra`, now with the resolver error in its line.

The ping container's network resolves as `start`'s does: `llm test --network
NET`, else the `--template`'s `job.yaml` `network:`, else the registry's
`config.yaml` `network:`, else none. With none, no `--network` argument is
passed and the container is on the default bridge. A gateway that resolves
only on the host, such as a tailnet name, needs `--network host`; otherwise
the ping fails `infra` with `getaddrinfo ENOTFOUND`. Every ping gets it,
including each `--hats` ping.

The image is the one `start` would run, ranked as `start` ranks it: `--image`,
else the template's, else the registry's `image:`/`base_image:`/`dockerfile:`,
else `RALPHD_IMAGE`, else the content-hashed image of this source tree (built on
a cache miss, as `start` does). The staged pi config files go in a host-visible staging directory
(`pi/<file>`, mode 0600, the layout of a run's config dir) mounted read-only at `/config`,
and are deleted afterwards. The entrypoint copies them into an agent-owned, writable
`~/.pi/agent`, as in a run, so pi can write `auth.json` beside them.

The output is one line per pair, `ok  <harness>  <model>` or `FAIL <harness>
<model>  <faultClass>: <message>`; `--json` prints a list of the per-pair
verdicts. The exit status is `1` if any pair fails. With `--no-ping`, or when no
docker daemon answers, the ping is skipped and successful resolution alone is
reported, which the output says explicitly.

A green `llm test` proves the profile parses, every reference resolves on *this*
host right now, and each harness the run would use reaches its endpoint,
authenticates and gets a completion back for each model id it would use. It does
not prove that a short-lived token will still be valid an hour into a job (rotate
through `PUT /config/llm`), or anything about quota and throttling under a real
job's load.
## 8. Fault model and resilience

A long autonomous run does not fail cleanly. It fails because a gateway returns
`503` for ninety seconds, because DNS resolution wobbles, because the provider's
stream is reset mid-token, or because a credential was rotated out from under
the container. None of those are the agent's fault, and none should cost the job
an iteration, an approach, or a task attempt.

`ralphd` therefore treats *whether* an iteration failed and *whose fault* it was
as two independent questions, answered by two independent mechanisms:

- `src/ralphd/engine/faults.py` holds `classify_fault()`, a pure function over
  one iteration's failure signals. It answers `None` (not a failure),
  `"infra"` (the LLM endpoint or the network between it and the container),
  `"work"` (the agent's own doing), `"signal"` (§8.2 step 5), `"rate_limit"`
  (the provider's rate-limit window is exhausted, §8.2) or `"refused"` (the
  provider refused the call in a way waiting does not fix, §8.2).
- `src/ralphd/engine/loop.py` holds the machinery that acts on that verdict:
  retry in place, refund the iteration, escalate the backoff, publish a
  degraded status, and give up on a wall-clock budget rather than an attempt
  count.

The verdict is recorded, not just acted on: it lands in the iteration's
`meta.json` and on the `iteration.end` event as `faultClass`, derived from the
same `_classify_result()` call the retry wrapper consumes. An operator reading
`faultClass: "infra"` on an iteration can be certain that is why the attempt
was retried and refunded.

### 8.1 What counts as a failure

Five signals, read off `IterationResult` (`src/ralphd/engine/runner.py`), make
an iteration a failure. Any one of them is sufficient.

| signal | source | meaning |
|---|---|---|
| non-empty `error_message` | a `message_end` assistant message with `stopReason: "error"` | the agent runtime recorded an error in band |
| `no_traffic_timeout` | the engine's startup-window watchdog | no parseable agent event at all within the window |
| `timed_out` | the full `iteration_timeout_s` firing | the iteration ran past its wall-clock ceiling |
| `interrupted` | a negative exit code, `SIGINT`, or exit `130` | the process was signalled |
| `exit_code` not `None` and not `0` | process exit | the agent process failed |

**Non-empty error text is a failure signal in its own right, whatever the exit
code says.** The agent runtime can report an in-band provider error — a gateway
reset surfaced as an assistant error message with zero token usage — and then
shut down cleanly with `exit_code: 0`. Keying the failure predicate off the exit
code alone makes that iteration look successful: the loop charges it to the
iteration budget, advances its progress bookkeeping, and moves on having
accomplished nothing, so a run of them burns the whole budget on iterations that
never ran. The predicate is therefore a disjunction over all five signals, and
`classify_fault()` returns a class for every cell of the
`{exit 0, exit nonzero} x {traffic, no traffic}` grid whenever error text is
present. The guard against over-reaching is equally load-bearing: exit `0` with
error text that is empty or whitespace-only is `None`, traffic or not, so
successes are never retried and never refunded.

`no_traffic_timeout` is deliberately distinct from `timed_out`. The watchdog in
`PiRunner.run()` waits `infra_startup_timeout_s` (default `150.0`) for the
*first* parseable event and then `SIGINT`s the process group. Without it, a
transient name-resolution failure that the agent blocks on internally consumes
the entire iteration timeout — up to forty-five minutes of wall clock — before
producing an error anyone can classify.

**A failed iteration costs one iteration, never the run** (tasks 010 and 011,
#28). Every one of those five signals — the timeout included — is a *recorded*
outcome, and so is anything the agent subprocess or its plumbing throws on the
way: the single `await self.runner.run(...)` in `_run_iteration_once` is wrapped
in the loop's iteration containment boundary, which catches `BaseException` and
turns whatever it caught into an ordinary failed `IterationResult` whose
`error_message` reads `engine iteration failure: <repr>`. Everything below that
boundary — `meta.json`'s `endedAt` and `faultClass`, the `iteration.end` event,
usage accounting, the infra refund of §8.4 — therefore still runs, which is why
the boundary sits at that one `await` and not around the run: a guard further
out can only end the job with an "engine error", losing the record of the
attempt that caused it. `BaseException` rather than `Exception` is deliberate.
The defect this closed was an `asyncio.CancelledError` escaping the runner's own
timeout plumbing — `wait_for` cancels the future it timed out on, so re-awaiting
that task re-raises, and `CancelledError` is a `BaseException` that no
`except Exception` in between could see — so a worker iteration blowing its
`iteration_timeout_s` killed the engine instead of failing one iteration. The
runner's timeout path now uses `asyncio.wait({pump_task}, timeout=...)`, which
leaves the task alone so `pi` can be `SIGINT`ed and its final output drained
within `runner.SHUTDOWN_GRACE_S`; the boundary is the structural half of the
same fix, so the next stray cancellation is contained too.

Two things are deliberately *not* contained, because both mean "stop, do not
start another iteration": `KeyboardInterrupt`/`SystemExit`, and a cancellation
genuinely requested on the iteration's own task from outside
(`asyncio.Task.cancelling() > 0`, which is `0` for a `CancelledError` that
merely leaked out of inner plumbing). `_run_job_core`'s outer guard stays
`except Exception` for the same reason.

### 8.2 Infra versus work

`classify_fault()` takes `error_text`, `exit_code`, `interrupted`,
`timed_out`, `no_traffic_timeout`, `produced_traffic`, `operator_abort` and —
since task 014 (#49 part 2) — `duration_s`,
plus the structured provider evidence `rate_limit`, `rate_limit_fresh`,
`http_status` and `error_type`, and applies exactly this order (the verdicts
are `None`, `"infra"`, `"work"`, — since task 013, #49 — `"signal"`,
`"rate_limit"`, `"refused"` and `"output_truncated"`, the tuple
`faults.FAULT_CLASSES`):

1. If none of the failure signals in §8.1 is present, return `None`. Nothing
   downstream runs for a successful iteration.
2. If `operator_abort` is set, return `"work"`. An operator-initiated stop is
   never an infra fault, so `POST /abort` and `POST /interrupt` take effect at
   once instead of being fought by a retry episode that keeps relaunching the
   thing the operator just killed.
3. If `no_traffic_timeout` is set, return `"infra"`. The watchdog only fires
   when nothing was ever observed; there is no work to blame.
4. If the error text matches the infra signature table (§8.3), return
   `"infra"`. The signature wins over traffic: a gateway-level DNS or
   connection failure that the agent surfaced after streaming partway is still
   the provider's fault.
5. Otherwise, if `produced_traffic` is true and `interrupted` is set, return
   `"signal"` (task 013, #49). A signal ended an iteration that had already
   reached the model, with no abort recorded for this run: it was terminated
   before it could fail on its own, so it is not the agent's `work` failure
   (`work` is the class that burns approach and task-failure bookkeeping), and
   nothing about it looks like an outage, so it is not retried either — the
   retry wrapper acts on `"infra"` alone. `interrupted` is set from the agent
   process's own exit status (a negative code, or 130) and from nothing else.
6. Otherwise, if `produced_traffic` is true, return `"work"` — **unless** the
   error is a bare `aborted` and the exit status is clean (`exit_code == 0`),
   in which case return `"infra"` (task 014, #49 part 2, re-answered by task
   117 / steering 005 — the answer to what was §16's open question 1, see
   §17). A one-word `aborted` after traffic, with a clean exit and no abort
   recorded for the run, is the provider hanging up mid-stream **at any
   duration**: no iteration that did real work exits 0 with nothing but that
   one word as its error text. Task 117 (steering 005) retired the duration
   bound (`faults.ABORTED_STREAM_MAX_DURATION_S`, 120s) this step used to
   carry — see §17 entry 1 for why an absolute clock could not be raised out
   of the failure it caused.
7. Otherwise return `"infra"`.

**The rate-limit rung sits between steps 2 and 3.** After the abort carve-out
(an abort is never waited out) and before the watchdog and signature rungs,
`faults.rate_limit_evidence()` decides whether the provider rate-limited the
iteration, and if so the verdict is `"rate_limit"` — never `"infra"`, `"work"`
or `"signal"`. It reads structured evidence only, which only the `claude-code`
runner reports (`IterationResult.rate_limit`, `rate_limit_fresh`, `http_status`,
`error_type`):

- a rate-limit report (`rate_limit_event.rate_limit_info`) that arrived during
  this iteration (`rate_limit_fresh`) with `status == "rejected"`;
- `error_type` `rate_limit` (the SDK's assistant-message error) or
  `rate_limit_error` (the API's own type);
- HTTP `429` together with an error type, a `rateLimitType` on the last report,
  or `rate_limit_error` in the error text.

A report carried over from an earlier iteration is not evidence: every
iteration is a new Claude Code process that reports its window on its first
request, so an old `rejected` can be stale. A pi error is text only, so a pi
`429` or `rate limit` keeps its `back-pressure` signature (§8.3) and stays
`"infra"`. The evidence is persisted in the iteration's `meta.json` (`rateLimit`,
`rateLimitFresh`, `httpStatus`, `errorType`, each only when reported), so
`ralphctl fault` and `ralphctl iteration` re-derive the same class. A
`"rate_limit"` verdict is waited out, not retried as an outage (§8.4).

**The refusal rung comes right after it.** `faults.matched_refusal()` looks the
error up in the refusal table (§8.3) and, on a match, the verdict is
`"refused"`, with the matched row as the explanation's `signature`. It reads
the error text, the structured `http_status` and the structured `error_type`,
so it decides for both harnesses: pi reports a provider error as the text
`<status> <json body>`, and the `claude-code` runner reports the status and
type as structured fields. Because it follows the rate-limit rung, a `429` is
never `"refused"`. Because it precedes the watchdog and signature rungs, a
refusal is never `"infra"`, even when its body reads infra-shaped (an
`Internal server error` text beside a structured `400`). A `"refused"` verdict
is not retried: the run pauses for the operator (§8.4).

**The truncation rung follows the refusal rung.** When the iteration's final
assistant message ended `stopReason: "length"` (pi's own value, and what
`harness/normalise.py` maps a claude-code `max_tokens` to) with no text
content, the runner sets `IterationResult.output_truncated` and the verdict is
`"output_truncated"`: the provider cut the reply off at its output-token limit
before it said anything usable. It is a failure signal in its own right even
with exit code 0 and no error text, so the iteration is no longer scored a clean
success. A `length` message that carries text is a usable reply and classifies
as before, and so does a message that ended `stop`, `toolUse` or `error`. The
class is recorded as `faultClass: "output_truncated"` in the iteration's
`meta.json` and `iteration.end` event, with `outputTruncated: true` in
`meta.json` (only when set) so `ralphctl fault` and `ralphctl iteration`
re-derive it. It adds no retry and no refund: `_run_iteration_with_infra_retry`
acts on `"infra"`, `"rate_limit"` and `"refused"` alone, so a worker, verify or
planning iteration that ends `output_truncated` is handled as any other
non-infra fault is.

**A judging hat retries a truncated or empty reply.** The two judging hats, the
peer `verdict_gate` and `review`, are the only places `output_truncated` earns a
retry, and both go through one helper, `_judge_reply_with_retry`, which holds
the whole rule (the cap, the refund, the `<hat>.retry` event and the
re-dispatch); `_verdict_gate_verdict` and `_run_review_iteration` each pass it
their own reader and re-dispatch. The rest of this paragraph is worded for the
gate; review differs only where the last sentences say. `_verdict_gate_verdict`,
the gate's single reply parser, re-dispatches the same hat as a fresh iteration
(`_dispatch_verdict_gate`) before it records any verdict when the iteration
ended `output_truncated`, or when the contract ladder ran out on replies that
were all empty (`empty_reply`). A truncated reply skips the ladder, because
re-asking the same hat with the same output budget cannot help. Each retry is
announced by one `verdict_gate.retry` event carrying `hat`, `attempt`, `cap`
and `reason` (`output_truncated` or `empty_reply`), and is capped by
`judge_retry_max` (`JobConfig.judge_retry_max`, `RALPHD_JUDGE_RETRY_MAX`,
default `2`, `0` disables the retry; a negative or non-integer value is refused
when the config is built). The failed attempt is refunded through the same
`infra` counter a rate-limit wait uses, so retries are never charged against
`--iterations` and the approach budget is untouched. A retry differs from the
attempt it replaces: its prompt appends the bounded-budget wording from
`prompts/judge_retry.md` (the previous attempt ran out of output budget, emit
the verdict within a bounded investigation), and its thinking/effort level is
one step lower on `off < minimal < low < medium < high < xhigh < max`
(`high` becomes `medium`; a hat at `off`, or with no level configured, keeps
what it has). A non-empty malformed reply and a well-formed `rejected` take the
ladder and the rejection they always take.

For `review` the retry fires on `output_truncated` (the contract ladder is
skipped for such a reply) and on `empty_reply` (the contract ladder, including
its re-asks, was exhausted on replies that were all empty: no text at all, or
only whitespace). Either way review is re-dispatched through the same
`_judge_reply_with_retry` as an uncharged fresh iteration, emits `review.retry`
with that `reason`, and the retry dispatch carries the same wording and the same
one-step-lower thinking level. When every retry also fails the run takes the
judge-fault route below (or, with no budget left, ends `unreviewed`)
and never parks. In a phase review's scope a judge iteration the engine cut
short (a crash or its own timeout) is retried the same way with no contract
ladder, `review.retry` carrying `reason` `judge_crashed` or `judge_timed_out`,
and the phase-scoped peer gate's `verdict_gate.retry` carries the same two
reasons; the cap stays `judge_retry_max`. A review reply that is non-empty but malformed is retried
the same way once its contract ladder is exhausted: `_read_review_reply`
reports `review_contract_unrepaired` (or `review_findings_unusable` for an
unusable findings channel) as the retry reason, so `review.retry` carries that
`reason`, and only when every retry also fails does the last pass, its flag
still standing, take the judge-fault route below through
`_review_contract_fault`. It never records a rejection.

**A judging hat with no verdict after every retry is an infra fault; it never rejects and never parks (v0.36 F.3).**
`_verdict_gate_verdict` returns `(approved, payload, no_verdict)`, where
`no_verdict` is `output_truncated` or `empty_reply` only when the hat produced
no verdict at all across the first attempt and every `judge_retry_max` retry.
`_step_verdict_gate` then calls `_park_judge_no_verdict` (the name is
historical) instead of recording a verdict. Nothing is archived, no composite
PRD is written, no `approach.verdict_recorded` is emitted for the gate, and
review's recorded `verified` verdict is unchanged. `gateRejectionEnding` is set
to the fourth value, `no_verdict_output_truncated`, and a
`verdict_gate.no_verdict` event (`hat`, `approach`, `reason`, `parked: false`,
`outcome`) is emitted. The fault then goes through `_judge_fault_backoff`: an
`infra_retry` event (`judgeFault: true`, `phase` the hat) books it on the
judge-fault episode, which has its own attempt and wait counters (an iteration
that reaches the model resets the wrapper's episode, and a judge fault is
exactly such an iteration) but the SAME outage budget
(`_outage_budget_for`, `infra_outage_budget_s`) and the SAME retry schedule
(`infra_retry_backoff_s`, capped by `infra_retry_backoff_max_s` and by what is
left of the budget); the failed attempt is refunded, `health` reads
`degraded` with `infraWait`, the wait goes through `_wait_out_backoff`
(`POST /retry` restarts the episode clock, a steer or an abort wakes it) and
the deadline moves out by the time waited. After the wait the gate is
re-dispatched as an ordinary first attempt with a fresh retry allowance and
`gateRejectionEnding` is cleared; a usable verdict resets the judge-fault
episode. With `judge_retry_max: 0` the fault follows the first failed attempt,
with zero `verdict_gate.retry` events. When the outage budget is spent, or the
iteration budget or the deadline is already spent, the run does not wait: it
ends `failed` with verdict `unreviewed` and a reason naming the hat and the
outage (`_finish_tail_unverified`), the recorded review verdict intact, never
`rejected`; `ralphctl resume` continues it. `ralphctl status` words the ending
`gate: no verdict (output truncated)`.

The same route serves `review`. When every review attempt is truncated,
`_step_review` calls `_park_judge_no_verdict("review", ...)` before
`_review_verdict` reads the reply, so no approach verdict is recorded for the
pass, nothing is archived, no composite PRD is written and no replan is entered.
A `review.no_verdict` event replaces `verdict_gate.no_verdict`. After the
backoff review (never the gate) is dispatched again as a fresh first attempt
with a fresh retry allowance; a spent outage budget ends the run `failed`,
`unreviewed` as above. A review whose contract ladder is exhausted over an
unreadable verdict claim (`review_contract_unrepaired`) or an unusable findings
channel (`review_findings_unusable`) on its first attempt and on every
`judge_retry_max` retry (with `judge_retry_max: 0`, on the first attempt alone)
takes the same route through
`_review_contract_fault`: a `review.contract_fault` event (`guard`, `approach`,
the first validation errors) is emitted, the backoff runs, and review is asked
again over the SAME approach (`review -> review` on `review_judge_fault_retry`);
a spent budget is `review -> finishing` on the fault's own guard, ending
`failed` with verdict `unreviewed` -- never a pause and never an
`operator_escalation`. A well-formed gate
`rejected` with a `reason` still takes the cure-pass and replan edges with zero
`verdict_gate.retry` events.

`produced_traffic` is derived in `LoopSupervisor._classify_result()` as
`state.reached_model(result.usage, spend_interrupted=...)`: billable tokens
were accounted for, or a live spend cap cut the iteration (v0.39, #321 C). The
cut only fires on money the model was paid, and pi can report that money with
no token counts (`usage.cost.total` alone), so a spend cut is never the
no-traffic shape step 7 scores as infra: it is never refunded or retried by
the infra wrapper, and the cap's outcome applies at the boundary (§4.5). `ralphctl
fault` and `ralphctl iteration` re-derive the same input from `meta.json`'s
`usage` and `spendInterrupted`.

Step 7 is the interesting default. **An unclassifiable failure that produced
no traffic at all is treated as infra, because nothing ran.** The alternative
default charges the job for an iteration in which the agent never reached the
model, which is precisely the accounting error §8.1 exists to prevent. Step 6
is the counterweight: once traffic exists, an unrecognised error is the
agent's own problem and stays `"work"`, so it keeps consuming approach and
task-failure bookkeeping instead of being retried forever.

A signal-terminated iteration that never reached the model deliberately keeps
falling through to step 7 (`"infra"`) rather than to step 5's `"signal"`: with
zero traffic it is textually indistinguishable from a provider-side stream
abort, and "nothing ran, so nothing is charged" is the rule step 7 exists to
enforce.

A bare `aborted` error is genuinely ambiguous and is therefore decided from
inputs rather than from the signature table: the agent runtime reports an
operator `/abort` or `/interrupt` and a provider-side stream abort with the
*same* text, so no regex can separate them. `operator_abort` (step 2),
`interrupted` (step 5), `exit_code` (step 6) and `produced_traffic` (steps 6
and 7) decide it instead — a bare `aborted` with a recorded operator abort is
`"work"`; with no traffic and no recorded abort it is `"infra"`; with traffic
and no recorded abort it is `"signal"` when a signal killed the process, and
`"infra"` whenever it arrived with a clean exit — regardless of duration.

**What is left, deliberately.** A genuine agent crash whose *entire* final
error text happens to be the single word `aborted`, with a clean exit code,
still classifies as `"infra"` (step 6) rather than `"work"` — deliberately:
that text is identical to the real provider-side shape, and a crash reporting
nothing but that one word with a clean exit is vanishingly unlikely (a crash
reports what crashed). Task 014's original residual — the same shape past an
arbitrary duration bound — is gone along with the bound that created it; see
§17 entry 1 for the run that showed the bound could not be raised without
recreating the same failure further out.

### 8.3 The infra signature table

`faults._INFRA_TEXT_PATTERNS` is compiled case-insensitively into one
alternation. It is the entire contract for "is this the provider's fault"
when traffic exists, so it is specified family by family.

| family | patterns | what it means |
|---|---|---|
| DNS | `ENOTFOUND`, `EAI_AGAIN`, `getaddrinfo` | the gateway hostname did not resolve, permanently or temporarily |
| TCP | `ECONNREFUSED`, `ECONNRESET`, `ETIMEDOUT`, `EHOSTUNREACH`, `ENETUNREACH` | no usable connection to the endpoint |
| broken stream | `EPIPE`, `socket hang up`, `premature close` | the response stream died mid-flight |
| TLS | `TLS handshake`, `SSL handshake`, `certificate verify failed` | the transport could not be secured |
| opaque transport | `connection error` | the SDK's own catch-all, reported as a bare `Connection error.` |
| gateway 5xx | `bad gateway`, `gateway timeout`, `service unavailable`, `ServiceUnavailable`, `internal server error`, `50[234]` | the endpoint answered, with a server-side failure |
| back-pressure | `429`, `529`, `rate[ _-]?limit`, `throttl`, `overloaded` | the endpoint is refusing load, and waiting is the correct response (structured rate-limit evidence is decided before this table, §8.2) |
| Bedrock stream | `ModelStreamErrorException` | the upstream terminated a Bedrock response stream |
| capacity and quota | `quota`, `capacity` | the account or region has nothing left to serve |
| CLI probe | `claude_code_version_probe_(failed\|empty)`, `codex_version_probe_(failed\|empty)` | the harness's own `<cli> -v` / `--version` pre-flight probe timed out, could not be run or printed nothing, so the CLI's version is unknown (it is not "too old") |

The numeric patterns are word-bounded (`\b50[234]\b`, `\b429\b`, `\b529\b`) so a
request id or a token count containing those digits cannot trigger a match. The
opaque `connection error` row earns its place because an SDK that swallows the
underlying `errno` and reports only `Connection error.` produces the single most
common live shape; without it, the most frequent real-world infra fault falls
through to step 5 and is scored as agent failure whenever traffic preceded it.

The table is asserted family by family in `tests/unit/test_fault_classifier.py`, with
every family case passed as `produced_traffic=True, exit_code=1` so that only a
signature match can produce `"infra"` (a no-traffic case would be `"infra"` via
step 6 and the assertion would be vacuous). The negative cases matter as much:
ordinary agent failure text — `pytest exited 1: 3 failed, 12 passed`, an
`AssertionError`, a `ruff check failed`, an agent giving up on a merge conflict
— must stay `"work"` with traffic observed, so the table cannot quietly swallow
genuine work failures into an infinite retry.

**The refusal table.** `faults.REFUSED_SIGNATURES` sits beside the infra table
and has the same shape: one `(family, regex)` row per refusal, each family
described in `faults.REFUSED_FAMILY_DESCRIPTIONS`. `matched_refusal()` returns
the first row, in table order, whose pattern matches the error text or the
error type.

| family | pattern | what it means |
|---|---|---|
| `cc-version` | `claude_code_version_too_old` | the Claude Code CLI is below `CLAUDE_CODE_MIN_VERSION`, or its version cannot be read |
| `cc-cli-missing` | `claude_code_cli_not_found` | the Claude Code CLI is not there |
| `cc-root` | `claude_code_runs_as_root` | the agent uid resolved to 0, so the wrapper was never spawned |
| `cc-endpoint` | `claude_code_endpoint_not_configured` | a claude-code hat routed to the profile's Anthropic-compatible endpoint (`anthropic_compatible`) has its endpoint or token variable unset; it never falls back to the subscription |
| `codex-version` | `codex_version_too_old` | the Codex CLI is below `CODEX_MIN_VERSION`, or its version cannot be read |
| `codex-cli-missing` | `codex_cli_not_found` | the Codex CLI is not there |
| `codex-gateway` | `codex_gateway_not_configured` | the `codex` wrapper found `AIGW_OPENAI_BASE_URL` or `AWS_BEARER_TOKEN_BEDROCK` (or the provider's declared variable) missing and never started `codex`: a configuration fault, fixed by using an OpenAI-gateway LLM profile |
| `extra-usage` | `Third-party apps now draw from your extra usage` | a subscription token was refused for a third-party client (#284) |
| `invalid-request` | `invalid_request(_error)?` | the provider rejected the request as invalid |
| `authentication` | `authentication_(error\|failed)` | the provider rejected the credentials |
| `permission` | `permission_error` | the credentials lack permission for the request |
| `not-found` | `not_found_error` | the provider does not know the model or resource |
| `model-not-found` | `model_not_found` | the gateway or provider does not know the model asked for (claude-code only: needs the structured `http_status`) |

**The three probe outcomes.** Both harnesses' `cli_version` (claude-code runs
`<cli> -v`, codex `<cli> --version`) tells three outcomes apart, and `version_gate`
maps each to its own in-band error: (1) a version read from either captured
stream (stdout first, then stderr): it is compared to the minimum whichever stream
carried it, and below it (or unparseable) is `*_version_too_old`, refused; (2) no
version in the output: output that is present (on stdout or stderr) with no version
in it is `*_version_too_old` ("could not read the version"), refused, while a CLI
that ran and printed nothing at all is `claude_code_version_probe_empty` or
`codex_version_probe_empty` ("printed nothing ... its version is unknown, not too
old"), and a missing file is `*_cli_not_found`, refused; (3) a probe that could not
finish: it timed out after `PROBE_TIMEOUT_S` (30 s) or raised an `OSError` while
the file exists (a file found through `PATH` counts even without its exec bit, so a
non-executable CLI is never "not found") is `claude_code_version_probe_failed` or
`codex_version_probe_failed`, whose message says what happened ("timed out after
30 s", or the OSError text) and never says "too old". `*_version_probe_failed` and
`*_version_probe_empty` match the `cli-probe` infra family (§8.3), the first row
of the signature table, so a CLI path that happens to hold a status number or
another family's word still reads as `cli-probe`, and the fault
classifier reads them as a transient infra fault under the outage ladder, never
`refused`: `*_version_too_old` is produced only for a version read below the minimum
or output present and unparseable. `cli_version` returns a
`ralphd.cli.versions.ProbeFailed` (a `str` naming what happened) for the third
outcome, `None` for present output with no version (or a missing file), an
`EmptyProbeOutput` for no output at all, and the version string for the first;
`--probe-version` reports `cli` null with an `error` for a probe that could not
finish or printed nothing.

The `model-not-found` row counts only with the structured `http_status` a `claude-code` runner reports (`faults.REFUSAL_FAMILIES_STRUCTURED_STATUS_ONLY`), never with a status token read from the error text. pi reports no structured status, so a pi gateway `404 model_not_found` keeps the class it always had (`"infra"`, in a run and in `llm test` alike): pi behaviour is unchanged.

A provider family (every row but the `cc-*` ones and the `codex-*` ones) counts only with an HTTP
`400`, `401`, `403` or `404`: the structured `http_status` when the runner
reported one, else the first `4xx`/`5xx` status token in the error text. A
`429` or a `5xx` never refuses, whatever the body says, so every infra family
above keeps its class. The `cc-*` families are the `claude-code` harness's own
pre-flight refusals, and the `codex-*` families are the `codex` harness's: no request
reached a provider, so they need no status.
The extra-usage row precedes `invalid-request` because its body also carries
`invalid_request_error`. The table is asserted family by family, for both
harnesses, in `tests/unit/test_fault_classifier.py` and `tests/component/engine/test_refused_fault.py`.

### 8.4 Retry, backoff and the outage budget

`LoopSupervisor.run_iteration()` routes the phases in `INFRA_RETRY_PHASES` —
`("planning", "worker", "review", "verify", "reflect")` — through
`_run_iteration_with_infra_retry()`, which re-runs *the same* phase and
iteration while the verdict is `"infra"`. Any other phase runs once via
`_run_iteration_once()`.

Each infra-classified attempt increments `_infra_refunded`, which
`budget_left()` subtracts from `iterations_used`, so a retried attempt never
costs the job an iteration — while `iterations_used` itself keeps rising, so
every attempt still gets its own iteration directory, number and transcript on
disk. `status.json`'s `iterationsUsed` publishes the charged figure
(`iterations_used - _infra_refunded`).

**Refunds survive a resume** (task 023, #32; task 014 added the third
counter; v0.24 task 015, requirement E.1, #169 renamed that third counter
from `grace` to `adjudication` when it retired the off-budget grace review
and handed the same off-budget-refund shape to the midrun
petition-adjudication episode). `_refund_iteration()` is the one place that
bumps any counter, and it writes all three to `status.json` as
`iterationsRefunded: {infra, steer, adjudication}` in the same breath — an outage
retry is precisely when a run is most likely to be killed and resumed. A
new engine process seeds the counters back from that field
(`_seed_refunds()`), each clamped into `[0, iterations_used]` with their
sum never exceeding it either. The alternative the PRD allowed — seeding
`iterations_used` from a charged count instead — is deliberately **not** taken:
that counter is also the number of the next iteration directory, so a resumed
engine would reuse a number a *finished* iteration already holds and
`begin_iteration_dir()` (§4.2) would archive a completed record as a crashed
attempt. What is discounted is the budget comparison, never the numbering.
Refunds also cannot be re-derived from the iteration dirs afterwards: an
adjudication episode is refunded and carries no `infra` faultClass at all.

*Residual limitation, deliberately unchanged:* the midrun adjudication
episode's own per-process guard (`self._petition_adjudication_seen`, an
obligation set rather than an approach-keyed count) is still per-process, so
a resumed engine may run one more bonus episode over an obligation an earlier
process already adjudicated in this same approach — the refund is a budget
fact that has to survive, the guard is a policy whose resume behaviour is not
part of #32.

The backoff is `infra_retry_backoff_s`, defaulting to
`DEFAULT_INFRA_RETRY_BACKOFF_S` in `src/ralphd/engine/config.py`:

    [2.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0]

Attempt *n* takes element `min(n - 1, len - 1)`, so **the last value repeats
for every further attempt** — an outage that outlives the schedule settles into
a five-minute poll rather than escalating without bound or resetting to the
bottom. The first step is two seconds because most gateway blips clear inside
one retry, and paying two seconds to find that out is cheaper than publishing a
degraded status. Each backoff is additionally clamped by
`infra_retry_backoff_max_s` (default `300.0`) and by whatever remains of the
outage budget, so one episode's cumulative wait can never overshoot the budget.

**The stopping rule is wall clock, not an attempt count.** An *episode* is one
continuous outage: consecutive infra-classified attempts with no iteration
reaching the model in between. Retries continue while the episode's cumulative
backoff wait stays under `infra_outage_budget_s` (default
`DEFAULT_INFRA_OUTAGE_BUDGET_S`, four hours). A gateway can be down for an
hour, and the correct response is to keep waiting, not to give up after three
tries. When the budget is spent, the run terminates with a reason naming the
outage duration, the attempt count, the seconds waited and the last error:

    infra fault: worker iteration failed throughout a 14403s infra outage
    (37 attempts, 14400s of the 14400s outage budget spent waiting):
    Connection error.

`infra_retry_max` is an explicit hard cap, **honoured only when set**: its
default is `None`, meaning no attempt cap at all, and when an operator sets it,
reaching it terminates the episode with a reason naming the attempt count.
Each of these knobs has an environment override
(`RALPHD_INFRA_STARTUP_TIMEOUT`, `RALPHD_INFRA_RETRY_BACKOFF_S`,
`RALPHD_INFRA_RETRY_BACKOFF_MAX_S`, `RALPHD_INFRA_RETRY_MAX`,
`RALPHD_INFRA_OUTAGE_BUDGET_S`), so changing one needs no `job.yaml` edit.

`_reset_infra_episode()` ends the episode as soon as any iteration produces a
non-infra verdict, and the next outage gets the full schedule and the full
budget again — a job that hits a thirty-second glitch every hour is never
slowly starved of retry budget by the earlier ones.

**Phase-local error budgets are never charged for an infra fault.** The
precedence is that the wrapper handles an infra verdict entirely in place and
only returns to the phase's own logic once the result is no longer an infra
fault, or once the wrapper gave up — in which case `_abort_reason` is set and
`budget_left()` is already `False`, so `_verify_task`'s
`MAX_VERIFY_ERROR_RETRIES` loop (three) and the review steering loop both exit
at once rather than re-charging the same outage against their own counters.
Nothing in this path touches a task's `validationAttempts`; only an explicit
non-error verdict miss does that.

Waiting is not working time. `job_timeout_s` is wall clock, so a four-hour
outage would silently consume half of an eight-hour job and the run would die
of "timeout" having done nothing wrong. `_account_infra_wait()` therefore
extends both the internal deadline and its published twin `deadlineAt` by
exactly the seconds waited, adds them to `infraWaitTotalS`, and emits
`deadline_extended` so an extension is auditable rather than a silent clock
adjustment. One number drives the episode clock, `infraWaitTotalS` and the
deadline extension, so the three can never disagree. `infraWaitTotalS` is
seeded from `status.json` at startup and therefore survives `resume`.

**An operator pause must not eat the job's working time either (v0.14, requirement P,
#95).** `self.deadline`/`deadlineAt` used to be fixed at construction, so a run paused near
its deadline burned `job_timeout_s` doing no work — and once the deadline fell behind the
run, every remaining iteration got only the 60-second floor
(`min(cfg.iteration_timeout_s, max(60, int(deadline - now)))`). `_account_paused_wait()` is
the pause twin of `_account_infra_wait()` just above, sharing its deadline arithmetic
(`_extend_deadline_by`) but its own running total, `pausedTotalS` (published beside
`infraWaitTotalS`), and its own `deadline_extended` `reason` (`"operator pause"`, never
`"infra wait"`), so an operator reading the event log can tell the two credits apart
without cross-referencing anything else. The amount booked is measured at the wait site
itself — `_gate()`, via `_park_until_resumed()` — never in `pause()`/`resume()`: a pause
requested while an iteration is still running credits only the time the loop was actually
parked. `pausedTotalS` is seeded from `status.json` at startup, the same way
`infraWaitTotalS` is, and therefore survives `resume`.

**A rate limit is a wait, not an outage.** A `"rate_limit"` verdict (§8.2) is
handled in the same wrapper, before the infra path: the attempt is refunded
through `_refund_iteration("infra")` (so `iterationsRefunded.infra` counts
rate-limited attempts too), and `_wait_out_rate_limit()` waits until the
window resets, then the wrapper re-runs the **same** phase, extra text, prompt,
tier and task. The wait lasts until the window's `resetsAt` plus 0–60 s of
jitter (`_rate_limit_jitter_s()`). `resetsAt` is taken from
`unifiedWindows[rateLimitType]`, else the report's top level, and is accepted
as epoch seconds (milliseconds above `1e12`) or ISO 8601
(`faults.parse_resets_at`). With no reset known it waits
`RATE_LIMIT_UNKNOWN_RESET_WAIT_S` (15 minutes) and re-probes. The wait goes
through `_wait_out_backoff()`, so `POST /retry` wakes it (§8.5), an abort ends it
and returns the rate-limited result, and a steer wakes it only for the rest of
the wait to resume. It never touches the outage episode (`_infra_episode_*`,
`infraWaitTotalS`, `health`), never calls `_reset_infra_episode()` and is not
scored by the instant-failure streak. While it lasts, `status.json` carries
`rateLimitWait = {type, resetsAt, since}` (`null` otherwise), and it emits
`rate_limit_wait_started` and `rate_limit_wait_ended` (with `wokenBy`:
`reset`, `retry` or `abort`) and sends the notifier a message at each end. The
seconds actually waited extend the deadline (§4.5) through
`_account_rate_limit_wait()`, which adds them to `rateLimitWaitTotalS` (seeded
from `status.json`, so it survives `resume`) and emits `deadline_extended` with
reason `"rate limit wait"`. The loop keeps each harness's last rate-limit
report, and a `"rate_limit"` iteration that is returned (an abort) is skipped by
the stagnation bookkeeping and rolls back a claim made this pass, as `"infra"`
does.

**A ceiling on rate-limit waiting ends the run `failed` (v0.36 F.4).** Before a
rate-limit wait starts, `_wait_out_rate_limit()` compares the run's rate-limit
waiting so far (`_rate_limit_waited_s`, per process) plus the planned wait with
`rate_limit_max_wait_s` (default 86400, §6.2). A wait that would pass it does
not start. `_pause_for_rate_limit_ceiling()` (the name is historical) emits
`rate_limit_ceiling_reached` (no `operator_escalation`), sends the notifier a
message naming the window's reset in local time and `ralphctl resume <run>
--rate-limit-wait +N`, records `_failed_ending = "rate_limit_ceiling"` with an
abort reason naming the same command, and returns `"abort"`: the wrapper
returns the rate-limited result and the run winds down to
`_finish_tail_unverified`, which writes `state: failed`, `verdict: null` and
`ending: rate_limit_ceiling` (§5.2). The run never parks or pauses.
`ralphctl resume <run> --rate-limit-wait +N|N` writes the raised ceiling to
job.yaml's `rate_limit_max_wait_s`; the resumed engine seeds its ceiling from
the larger of that and `status.json`'s `rateLimitMaxWaitS`
(`main._seed_rate_limit_max_wait`) and counts rate-limit waiting from zero
again. `ralphctl budget --rate-limit-wait` (`PATCH /config/budget`
`rateLimitMaxWaitS`) still changes the ceiling of a live run; it is read before
the next wait and written to `status.json` as `rateLimitMaxWaitS`.

**Do not start what will be cut.** At the top of every attempt, before
`_run_iteration_once()`, the wrapper reads the run's last rate-limit report for
the phase's harness (`_rate_limit_preempt_report()`). Only a phase on the
`claude-code` harness is considered; a pi hat never preempts, because rate-limit
state is per harness and pi reports none. When that report is `allowed_warning`
and its utilization (`faults.effective_utilization`: the top-level value, else
the `unifiedWindows[rateLimitType]` entry, else the highest window) is at or above
`rate_limit_preempt_utilization` (default 0.95), and its window has not already
reset, the wrapper waits for that window's reset through `_wait_out_rate_limit()`
with reason `"preempt"`: the same wait, events (each carrying `reason:
"preempt"`), notifier messages, deadline extension and ceiling as a rate-limited
iteration. It then forgets the report and starts the iteration. No known report
means no preempt. An abort during a preempt wait starts nothing and returns an
interrupted result with the error `aborted`. The loop does not reorder work to
route around a wait: a pi hat runs while a `claude-code` hat waits only when the
loop's next step is that pi hat.

**A refusal pauses for the operator.** A `"refused"` verdict (§8.2) is handled
in the same wrapper, after the rate-limit branch and before the infra path. It
is not retried and never touches the outage episode. The attempt is refunded
through `_refund_iteration("infra")`, because the work never ran, and
`_pause_for_provider_refusal()` (the name is historical) emits
`provider_refused` (`phase`, `iteration`, `family`, `message`: the provider's
error, scrubbed with `redact.scrub_text` and cut to 500 characters, and the
rest of that event's fields) and sends the notifier a message quoting the
scrubbed text. It emits no `operator_escalation` event, because that shape
routes a restarted episode into `review` over a rejected approach. It records
`_failed_ending = "provider_refused"` with an abort reason that names `PUT
/config/llm` (fix the LLM profile or credentials) and `ralphctl resume <run>`,
and returns `"abort"`: the wrapper returns the refused result and the run ends
`state: failed`, `verdict: null`, `ending: provider_refused` (§5.2). It never
parks or pauses. `ralphctl resume` starts a fresh episode, which clears `ending`
and re-runs the **same** work. A returned `"refused"` iteration is skipped by
the stagnation bookkeeping and rolls back a claim made this pass, as `"infra"`
does.

The degraded status contract is two fields, not a new state. **`state` stays
`running` throughout an outage**, because adding a `degraded` state value
would break every consumer's terminal-state logic. Instead:

| field | values | meaning |
|---|---|---|
| `health` | `"ok"` \| `"degraded"` | whether the endpoint is currently believed usable |
| `infraWait` | object or `null` | `null` unless the run is sitting in a backoff wait right now |

`infraWait` carries `since`, `attempt`, `error`, `phase`, `nextAttemptAt`,
`waitedS`, `budgetS` and `remainingS`. The same payload is emitted as an
`infra_wait` event, so the wait is visible to a follower of the event stream
and not only to whoever polls `/status` at the right moment. `infraWait`
returns to `null` when a wait ends, but `health` stays `"degraded"` until an
iteration actually reaches the model again: a run between two backoffs has not
recovered. Recovery is a single `infra_recovered` event that sets `health`
back to `"ok"`, emitted exactly once per episode.

**The fail-fast path survives all of this.** Unbounded patience is correct for
an outage and wrong for a broken environment: a malformed credential fails
instantly, identically and without traffic every time, and sitting out four
hours of backoff on it is useless. `_instant_failure_signature()` tells the two
apart with a stable signature — the exit code plus the error text with every
run of digits replaced by `N`, truncated at 200 characters — because transient
faults vary and take time, whereas a broken credential fails identically in
0.6s. An attempt counts toward the streak only while it runs under
`INSTANT_FAILURE_MAX_DURATION_S` (`5.0`), produces no assistant text and no
billed tokens, and carries the *same* signature as the streak. At
`MAX_CONSECUTIVE_INSTANT_FAILURES` (`3`) the wrapper stops with the
broken-environment diagnosis instead of the outage budget, so a broken
credential is diagnosed in seconds; the attempts are still refunded. The
verdict is memoised per result object, because the wrapper and the phase call
site both score the same result and double-scoring would inflate the streak. An
instant failure that *did* reach the model — a 0.3s Bedrock `502` with tokens
billed — goes back to the phase's own bounded error retry, since the
environment is demonstrably working.

The post-terminal `reflect` iteration is retried too, and reports its own
failure. It runs after the job already has a terminal state, so
`_outage_budget_for()` caps its episode at `REFLECT_OUTAGE_BUDGET_S` (`300.0`):
long enough to ride out the wobble that killed the job seconds ago, short
enough that a dead endpoint does not hold a finished run's container open for
hours. Two pieces of the job's own ending would otherwise make the wrapper a
no-op here, and `_begin_reflect_retry_window()` handles both — the episode
clock starts clean (a job that died of an outage arrives with the whole budget
spent), and an *engine*-recorded abort reason is parked for the duration and
restored afterwards, since `operator_abort_requested` is true for any recorded
reason and step 2 of §8.2 would otherwise score every reflect fault as
`"work"`. An *operator*-initiated abort keeps its veto in full: one attempt,
whatever it returns. When the job just ended on an infra fault,
`_reflect_pre_attempt_wait()` waits one backoff step first — emitting
`reflect_infra_delay` and then an `infra_wait` with `attempt: 0`, since the
delay precedes the episode's retries, which number from 1 — rather than firing
into the same dead endpoint in the same second the job died.

The outcome is recorded either way. `_record_reflect_outcome()` writes
`reflect: {ok, error, endedAt}` into `status.json` and emits `reflect_done`; on
failure it also writes `artifacts/reflection/FAILED.md` naming the error, the
time, the run id and the terminal state, because a silently swallowed reflect
failure is indistinguishable from `reflect` never having been enabled. On
**success** it removes that tombstone again (`_clear_reflect_tombstone()`,
emitting `reflect_tombstone_cleared`): the file is written per attempt but the
run dir outlives the attempt, so a failed episode's tombstone otherwise sits
beside the next episode's report claiming the run left no post-mortem (§12.2).
"Ran but
produced no report" counts as failure: a missing
`artifacts/reflection/report.md` is a reflect failure even on a clean exit,
since the report on disk is the deliverable. Reflect can never rewrite the
job's terminal state, verdict or reason.

One path renders **no verdict**, and says so rather than inventing one: a
`SIGTERM`/`SIGINT` reaching the engine (`ralphctl stop`, a raw `docker stop`, a
host shutdown) runs `abort_on_signal()`, which fires the child killer and hands
the job a terminal state — with `SIGKILL` already counting down. Attempting
reflect there manufactures a failure out of the engine's own teardown, so
instead `_record_reflect_not_attempted()` writes `reflect: {ok: null,
attempted, skipped}`, emits `reflect_skipped`, spawns no iteration and
deliberately writes **no** `FAILED.md`: the tombstone asserts the reflection was
tried and failed, and a stopped run must not look like one whose post-mortem
broke. It equally does not *remove* a tombstone an earlier attempt left: a
signal that stopped this engine does not make that earlier failure untrue, and
only a report on disk contradicts it. `attempted: false` is the signal-before-the-phase case, `attempted: true`
the signal-mid-attempt one; `ok: null` is what keeps `ralphctl status` and the
hub, which both gate on `ok === false`, from reporting a failure that did not
happen (they print `reflection: not attempted (…)` instead). The same record,
with the spend cap as its reason, covers a reflection a spent cap refused
(`attempted: false`) or a live spend interrupt stopped (`attempted: true`)
(§4.5). An *API* abort is
not a signal: the engine is still alive and still owes a post-mortem, so it
keeps its one attempt.

### 8.5 Skipping the wait

An operator watching a five-minute backoff often knows something the engine does
not — that the gateway is back, that the credential has been rotated.
`POST /retry` acts on that, and the host CLI and the hub both drive this same
route rather than a side channel of their own.

The backoff is not `asyncio.sleep()`. `_wait_out_backoff()` awaits an
`asyncio.Event` under a timeout, so setting the event releases the loop task
immediately. It returns the seconds *actually* spent, clamped to the planned
backoff, and those are the seconds booked into the episode clock,
`infraWaitTotalS` and the deadline extension — a wait cut short is never
accounted as a full one.

Waking the wait also **restarts the outage-budget episode clock**
(`_infra_episode_waited_s = 0.0`). The operator asserting "it is back" is new
information, and a run that has already sat out most of its budget must not
die of budget exhaustion one attempt after being told to try again. The
attempt counter is deliberately *kept*, so repeated impatient retries keep
escalating the backoff instead of hammering a still-broken endpoint.

The route is narrow by design. It does not unpause a paused run — that is
`POST /resume` — and it does not touch steering. A degraded run is not paused;
it is waiting out an outage, and the two conditions are independent. When the
run is not in a backoff wait there is nothing to wake, and the API answers
`409` rather than silently pretending to have acted. An `infra_retry_now`
event records that the operator asked.

A rate-limit wait (§8.4) is woken the same way: `retry_now()` accepts it while
`_rate_limit_waiting` is set, the `infra_retry_now` event carries the wait as
`rateLimitWait`, and the same work re-runs at once. Only the seconds actually
waited extend the deadline. The outage episode clock is not involved.

### 8.6 Cost and usage accounting

The agent runtime reports per-message token counters (`input`, `output`,
`cacheRead`, `cacheWrite`, `totalTokens`) and, sometimes, a `usage.cost.total`
price. `_accumulate_cost()` in `src/ralphd/engine/runner.py` folds those into
the iteration's `usage` under one rule: **a missing price is not a price of
zero.**

A `codex` iteration carries no price from the CLI, so `CodexRunner._account_cost` prices it from the run's `pricing` source: a rate in the operator's `pricing:` map gives `costUSD` (`costPriced: true`), a rate only a built-in table has is derived through `PricingSource.derive` into `costDerivedUSD` exactly as an unpriced pi call is, and a model with no rate stays unpriced as in the rows below, never free. Its usage carries `costBasis: metered`, and the loop stamps `payer` and `basis` from `JobConfig.billing_for("codex")`.

| observed | recorded |
|---|---|
| price reported | added to `costUSD`; `costPriced` set to `true` unless already `false` |
| no price, tokens billed | `costPriced: false`, and **nothing** added to `costUSD` |
| no price, nothing billed | `costUSD` accumulates an integer `0` — `$0` is the truth |
| a price of exactly `0`, tokens billed | treated as *no price*: `costPriced: false`, nothing added to `costUSD`, plus `costZeroQuoted: true` and a warning naming the model |
| a price of `0` on a route declared free | `costUSD: 0.0`, `costPriced: true`, `costFree: true` — the one believable `$0.00` |

A fully unpriced iteration therefore has no `costUSD` key at all — unknown, not
zero — and a mixed one keeps its priced subtotal flagged. Real gateways bill
plenty of tokens while reporting no cost block, and coercing that to zero
reports a whole run as `$0.0000` with no way to tell "free" from "unknown".

**An implausible zero is not a price either.** `pi` zero-fills its cost block
when the resolved model definition carries no rates, so a gateway can quote
`costUSD: 0` with `costPriced: true` over half a million billable tokens.
`state.is_zero_quote()` recognises the
shape — a quoted zero alongside non-zero `billable_tokens()`, with the
no-traffic sentinel and a declared-free route exempted — and `cost_status()`
applies it **on read as well as on write**, so a run dir written by an older
engine reports honestly rather than confidently. Freeness is only ever
*declared*, never inferred from a zero: `pricing.free` patterns mark the usage
`costFree: true`, the only bool carried up into the `byPhase`/`byApproach`
rollups, and it is carried only while every contributor to the bucket was free:
a bucket that mixes priced money (or billed-but-unpriced tokens) with free
iterations is priced.

The anomaly is announced once, as a warning (`COST_ZERO_QUOTE_NOTICE`) when
`_accumulate_cost` meets the quote. Under an effective `subscription` basis a
$0 quote is the route's expected price, so no warning is logged: the loop tells
the runner the call's basis (`runner.run(billing_basis=...)`, from
`JobConfig.billing_for(harness, model)`, absent for a run without `billing`)
before the message is accounted, because the stamp itself comes only after the
iteration. `metered` and `chargeback` calls and unstamped runs warn as before,
and the usage fields (`costZeroQuoted`, `costPriced: false`) are recorded
either way.

**A subscription bills nothing per token.** An iteration on the `claude-code`
harness (a hat on a model the profile's `anthropic_compatible` block maps is
metered instead, E.6: its SDK price counts in no bucket and its cost is derived
from the operator's rate for the ralphd ref or recorded unknown) records exactly `costUSD: 0.0`, `costFree: true` and
`costBasis: "subscription"`. It never carries `costZeroQuoted` and is never
derived from a rate table: the runner reads no pricing for it. The SDK's own
list-price figure (`total_cost_usd`) is kept as `listEquivalentUSD`, a separate
number that `state.merge_cost_flags` and the usage accumulators sum per phase,
approach, tier and task but never add to `costUSD`. A bucket whose contributors
are all subscription has `costBasis: "subscription"` and cost source
`subscription`; one that also holds any other billed traffic has
`costBasis: "mixed"`. A subscription `0.0` is not a price
(`state.price_reported`), so it never turns an unknown bucket into a partial
one. `cost_breakdown` carries a top-level `listEquivalentUSD`, and `ralphctl
cost`, `ralphctl status` and the hub show it as a separate `list-equiv:` line
(a stat card and a column in the hub), never as part of the cost.

**Cost grouped by payer (#298, v0.32.1).** A run whose job.yaml carries
`billing` (§6.2) stamps `payer` and `basis` on every iteration's, router call's
and contract call's usage (`LoopSupervisor._stamp_billing`, before anything
reads it), and `state.accumulate_payer_usage` folds the stamped usage into
`usage.byPayer` beside `byPhase`/`byApproach`/`byTier`, with the same
accumulator. Nothing names a vendor: the rows are whatever payer labels the
profiles declared, and several profiles may share one. A `metered` or
`chargeback` stamp only labels the usage. A `subscription` or `free` stamp
makes a `pi` route's cost `0.0` and moves its quoted and derived money into
`listEquivalentQuotedUSD`/`listEquivalentDerivedUSD` (summed into
`listEquivalentUSD`); a `claude-code` iteration on the subscription route already has that shape, and one on a mapped `anthropic_compatible` model (E.6) is metered and keeps its operator-rated `costUSD` under its `metered`/`chargeback` stamp.
`state.payer_view` is the one wording of the table, used by `ralphctl cost`,
`ralphctl status`, the hub and the run record: a `spend:` headline (metered
and chargeback money as ONE `~` figure when any of it was derived -- a
deliberate exception to `format_cost`'s never-sum rule, with the quoted/derived
split kept in each payer row's footnote and in the unchanged `cost:` line --
then the zero-priced bases at `$0.00` with what they would cost at list), one
row per payer (payer, basis, tokens, cost, list-equivalent) with its model
rows, and a note that by phase, by approach and by tier are alternative
breakdowns of the same total. When `byPayer` covers fewer tokens than the
total (a run resumed across the upgrade) the headline is withheld and a notice
says how much is covered. A run without `byPayer` renders exactly as before.

**What counts as spend (#321, v0.39).** The engine keeps the run's spend in
`status.json`'s `spend` key, per hat and `total`, for each approach
(`byApproach["<n>"]`) and for the run so far (`overall`). A hat is the iteration's
phase with any tier suffix dropped, so `worker.trivial`, `worker.normal` and
`worker.hard` all count as `worker`. At the end of every iteration
(`RunDir.record_spend`, called beside `_accumulate_usage`) the engine adds that
iteration's `state.iteration_spend(usage)` to its hat's counter and to `total`, at
both levels: the quoted `costUSD`, plus the host-derived `costDerivedUSD`, plus
`listEquivalentUSD`. A subscription-billed iteration therefore counts at its
list-equivalent price, never at its `$0` `costUSD`. The payer stamp moves money
into `listEquivalentUSD` rather than copying it, so nothing counts twice. Router,
brief and contract-repair calls are not iterations, but their cost IS counted, the same
way, when the call finishes (`_run_side_call`): a router call into the `router`
hat's counter, a PRD brief call (§4.8) into the `brief` hat's counter, a contract re-ask into the hat whose payload it repairs, and both
into `total`, at both levels; neither charges an iteration slot. A new approach
adds a new `byApproach` key, so its counters start at zero while `overall` carries
on. The counters live in status.json, so `resume` reads them back unchanged. A run
dir with iteration records and no `spend` key (0.38) has the counters rebuilt at
engine start from `iterations/NNNN/meta.json`, with the same function, so they equal
the sum of those records' costs. A run with no finished iteration writes no key.

**Provider counters (#325, v0.40).** The `spend` key also carries the same spend per
provider, beside the hat counters:
`providers: {overall: {<provider>: usd}, byApproach: {"<n>": {<provider>: usd}}}`. At the
end of every iteration (`RunDir.record_spend`) the amount that goes to the hat and
`total` counters is added, unchanged, to the counter of the iteration's provider at both
levels. The provider is `llm._provider_key` of the iteration's `meta.json` `model`: the
text before the first `/`, and the tier leaf's own provider for a tiered hat, so two
tier leaves on different providers count under their own. A subscription-billed
iteration counts at its list-equivalent price under its provider. An iteration whose
record carries no `model` counts under no provider; its hat counters are unaffected. An
unpriced iteration is charged at the family rate (`spend_caps.counted_spend`, the dearest
rate of the model's family, never $0) when its hat or `total` has a cap, and also when
only its provider has one: that `counted` amount, not $0, is added to the hat counters
and to both counters of its provider. A run with no cap at all counts it as on 0.39. The
provider counters live in status.json and `resume` reads them back unchanged. A 0.39 run
dir has no provider counters, because its `spend` key has none or is absent: they are
rebuilt at engine start (`RunDir.seed_spend`, and on every read until then) from the
iteration records' `model`, with the same per-iteration function. The rebuild leaves
every legacy hat key and value in `overall` and `byApproach` exactly as persisted, so
only the `providers` map is added, and a hat counter later rises by what the iteration
cost, as before.

The read-only readers of a stopped run's dir (`resume`'s preflight, `status`, `cost`, the
hub) rebuild only when the run configures a provider cap (`spend_caps.has_provider_caps`).
Without one they read `status.json`'s persisted `spend` as 0.39 does and never replay the
records: a counter the document lacks reads as zero, so an absent `spend` key shows $0.00
on every surface, while a present but stale document (its latest record's counter update
never landed) shows its persisted counters on every surface.

`cost_status()` in `src/ralphd/engine/state.py` collapses a usage dict to
`None` (fully priced, or nothing billed), `"derived"`, `"partial"` or
`"unknown"`. Run totals mix priced and unpriced iterations, and the mix reads
as *partial*: a known subtotal plus an explicit admission that the rest is not
known. `format_cost()` is the one shared formatter, and its vocabulary is fixed
by `COST_UNAVAILABLE = "unavailable"`,
`COST_PARTIAL_SUFFIX = "+ (partial, rest unavailable)"` and
`COST_DERIVED_WORD = "derived"`:

    $0.56                                  fully priced
    $0.56+ (partial, rest unavailable)     some iterations unpriced
    unavailable                            nothing priced at all
    ~$0.45 derived                          host-side rate table only
    $0.56 + ~$0.45 derived                  quoted plus derived
    $0.56 + ~$0.45 derived, partial (rest unavailable)

**An unknown cost renders as `unavailable` and never as `$0.0000`.** Only a
float `costUSD` counts as a quote (`_has_reported_price`); the integer `0` a
no-traffic iteration contributes is not one, and neither is an implausible zero.

An optional host-side pricing map fills the gap the provider leaves — for a
gateway-local model id, no upstream table can ever know the rate. It lives
under the registry `config.yaml`'s `pricing:` key, is inlined into the run's
`job.yaml` by `ralphctl start`, and is also settable directly or via
`RALPHD_PRICING` as JSON. Rates are USD **per million tokens** keyed exactly
like the usage counters (`RATE_KEYS = ("input", "output", "cacheRead",
"cacheWrite")`); an absent cache rate falls back to the *input* rate rather than
to zero, since pricing cached tokens at `$0` is the same class of lie this
feature exists to remove. `aliases:` resolves a local model id to a canonical
one in exactly one hop, longest pattern first, with a trailing `*` preserving
the matched tail (`"aigw-openai/*"` to `"openai/*"`); `models:` then prefers an
exact key over the longest wildcard; `free:` lists the patterns whose `$0.00` is
to be believed. A malformed entry is logged and ignored rather than fatal — a
typo in an optional cost annotation must never stop a job from running — and an
empty map derives nothing.

**A shipped rate table is opt-in, and says how old it is.** Writing a map by
hand is the wrong ask for a route whose public rates are published, so
`engine/pricing_aws.py` ships the AWS Bedrock rates (USD/Mtok, one entry per
model id) with a generated alias map for the gateway spellings, exposed as an
ordinary `PricingMap` through `pricing_map()` so there is one matcher rather
than a second resolver. Region prefixes are deliberately *not* collapsed — an
EU or AU route is not priced at the US rate — and an unknown id resolves to
nothing, because `unavailable` beats a guessed neighbour. The table carries a
machine-readable `AS_OF` date, `STALE_AFTER_DAYS`, and a `staleness()` verdict
surfaced through `GET /config`; `tools/refresh_bedrock_rates.py` regenerates and
re-checks it.

Which tables may price a run is one knob, `price_strategy`
(`PRICE_STRATEGIES = ("none", "aws")`, default `none`; settable in `job.yaml`, an
LLM profile, the registry config, `RALPHD_PRICE_STRATEGY`, or
`ralphctl start --price-strategy`, and reported by `GET /config` as the
**effective** value, so an unrecognised setting shows as the `none` it behaves
as). `resolve_pricing()` builds either the operator map alone or a
`PricingChain` of operator map then built-in table; a chain never merges rate
dicts — the first layer that can price an id answers for it, so exactly one
table prices any message and an operator's typed rate always wins over a shipped
one. `GET /config`'s `priceTables` names the layers in precedence order (`"operator
map"`, the built-in table's `TABLE_NAME`, or `NO_TABLE` when nothing can price
this run), which is the difference between "this run's cost is unknown" and
"nothing here could ever have priced it".

**A derived cost is never conflated with a provider-reported one.** It
accumulates into its own `costDerivedUSD` field, carries its own `costDerived`
marker, is never folded into `costUSD`, and is always rendered with a `~` and
the word `derived`. `costPriced` stays `false` either way, because the provider
still quoted nothing usable, and `costDerived: false` means at least one unpriced
message had no rate, so part of the cost remains genuinely unknown. Derivation
fires for an implausible zero exactly as it does for an absent price — otherwise
the feature would miss the route it was written for — and it prices the id the
iteration *observed* when the operator pinned no model reference, since an
unpinned run is precisely the one whose id the engine never chose.
`GET /config` reports the map through `PricingMap.describe()`.

Rendering happens once, on the server. `costDisplay` — the output of
`format_cost()` — is attached to the usage total and to every `byPhase` and
`byApproach` bucket, and omitted when there is nothing to say. **Surfaces
consume `costDisplay` rather than re-deriving a string from the numeric
fields**, so a browser tab, a terminal and an API client cannot disagree about
whether a figure is partial or derived.

### 8.7 Vanished containers, repair and doctor

A run whose recorded state is non-terminal (`NONTERMINAL_STATES` is
`("starting", "running", "paused", "awaiting_input", "finishing", "exhausted")` -- task 012, #56, adds
`finishing`: an engine that dies mid-reflect leaves a dangling run exactly like
one that dies mid-worker; v0.18 task 036, #142, adds `paused` for the same
reason, since an engine held on a review-channel pause still
owns the run through an in-process `asyncio.Event`, and v0.36 adds
`awaiting_input` for the same reason (an engine parked on a findings question
owns the run the same way); v0.36 requirement G
adds `exhausted` for the budget hold, resume-eligible and never terminal) while **no container is
running for it** is a dangling run. It is the shape a host reboot, an OOM kill or a `docker rm`
leaves behind, and the run dir alone cannot distinguish it from a run that is
working normally.

Liveness therefore has **three** states, not two (issue #31): no container by
that name exists (`absent`), one exists and is running (`running`), one exists
and has exited (`exited`). Only `running` means a live engine owns the run dir;
the other two are both dangling. The distinction lives in the one shared
helper the four surfaces (`status`, `doctor`, `repair`, auto-resume) call, not
in the surfaces, because the original defect was not a missing check anywhere
— it was one caller reading "a container record exists" as "something is
alive", which silently blinded all four. The two dangling shapes share a
remedy but not a diagnosis: an exited container is still there to be inspected
(`docker logs`), so each surface words them apart from one shared table.

`status` detects it by pairing the recorded state with a container lookup by
name and surfaces it explicitly:

- a warning line stating what happened to the container (gone, or present but
  exited), backed by a `dangling` field (either shape) and a
  `containerLiveness` field naming which one, so the condition is
  machine-readable and not only a rendering flourish. The older
  `containerGone` field keeps its narrower pre-#31 meaning — `true` only for
  the vanished case — rather than widening under a name that would then be
  wrong for half the runs it covers. A host with **no `docker` client at all**
  adds a fourth *reading* (not a fourth docker state): `containerLiveness`
  is `"unknown"`, `containerGone` is `false`, the warning says the liveness
  could not be checked here, and `status` still exits 0 off the run dir. A
  docker client that ran but got no answer for the container (an unreachable
  daemon, a permission refusal, a malformed reply) reads `"unknown"` the same
  way: only docker's own missing-container response is the vanished case;
- task counts read from the run dir rather than from the engine, since there
  is no engine left to ask;
- **staleness instead of a growing live elapsed time.** A dangling run's
  duration is frozen and the display switches to a "since last update"
  reading derived from `sinceLastUpdateSeconds`. A ticking elapsed counter on
  a dead run is an actively misleading display.

`doctor` sweeps the whole registry rather than one run and reports two
findings without changing anything: `danglingRegistryEntries` (recorded
non-terminal, no *running* container, each entry naming its `liveness`) and
`strayContainers` (a container with no
registry entry). Report-only is the default because both findings have benign
explanations, and each carries a suggested remedy — resume first for a
dangling run, or record the truth if resuming is not wanted. `doctor --fix`
auto-resumes exactly what that sweep matches, so both dangling shapes are
auto-resume-eligible; `resume` itself already removes an exited container
occupying the name before starting a fresh one. `doctor` also names the
run-secrets mount (v0.19 requirement E.4, #150/#152, task 020)
registry-wide, unconditionally, since it is not tied to any one run: the
mode-0700 host directory `start`/`resume` bind at
`petitions.DEFAULT_RUN_SECRETS_DIR` for the petition-adjudication MAC key, and
the `events.jsonl` `petition_adjudications_recorded` MAC witness that is the
documented fallback authentication check whenever no key survived into it
(§5.2's `runSecretsMount` is the per-run answer to whether one actually did).

`doctor` also probes the job image's Claude Code runtime (`claude_code_runtime`):
it runs the wrapper's `--probe-version` with the image's own `python` and passes
when the Claude Agent SDK imports and the CLI it bundles reports a version at or
above `CLAUDE_CODE_MIN_VERSION`. A probe that cannot be made (docker down, image
absent, a derived supply with no single tag, an unparseable answer) is
report-only, with no `checks` key, because an unanswerable question is not a
broken image.

`doctor` likewise probes the job image's Codex CLI (`codex_runtime`) with
`python -m ralphd.harness.codex --probe-version` and passes when it reports a
version at or above `CODEX_MIN_VERSION`. A missing or too-old Codex fails the
check when a registry job runs a hat on `codex` and is an advisory line, with
no `checks` key, when none does. `ralphctl llm test --harness codex` pings the
profile's model on the codex harness through `CodexRunner`
(`ralphd-engine --llm-ping --harness codex`).

`repair` is the guarded editor for the run dir. It refuses to touch a run
whose container is actually running, exiting `5`, because editing state under
a live engine produces a run dir that contradicts itself. `--set-state`
validates the target state, writes a `reason` recording that this was an
operator repair and what had happened to the container (vanished, or exited
without the engine recording a terminal state), and appends a `repair`
audit event, so a hand-edited terminal state is never indistinguishable from
one the engine wrote. `--env KEY=VAL` updates the persisted env wiring
(`env-wiring.json`) in place for the next resume; only the key *names* are
recorded in the audit trail, never the values.

### 8.8 Self-recovery, on by default

Automatic resurrection of a job is a policy decision. A host that reboots
nightly wants dangling runs picked back up; a host where a container died
because the job was making things worse does not.

**Self-recovery is on by default since v0.7** (requirement O), and the default
literal is written in exactly one place: `AUTO_RESUME_DEFAULT = True` in
`src/ralphd/cli/main.py`. A default that appears in two places is a default
that will eventually disagree with itself — one copy in a flag definition, one
in a config loader, and no way to tell which one a given run obeyed. Every
consumer reads the single constant, which is why the flip itself was one line.

It shipped OFF in v0.5 on purpose: the two rules that make it safe had to be
validated against real runs before they became load-bearing for everybody —
the crash-loop guard (below) and "never resurrect a run the operator killed"
(also below, narrowed in v0.7 so an *accidental* self-inflicted signal, §4.6,
is still resumable). Both now are. The default flipped because the failure it
prevents is the common one for an unattended run: a host reboot or an
OOM-killed container leaves the job dangling until a human notices, spending
the rest of its wall-clock budget doing nothing, while the failure an ON
default risks is bounded by the guard to a handful of containers.

Opting out is per run or per registry, and is what an operator who disagrees
reaches for: `start --no-auto-resume`, or `ralphctl config set auto_resume
false` for every run in the registry. Opting *in* explicitly is still
`start --auto-resume`. Either way `start` writes an `auto-resume.json` marker
in the run's config dir recording the value it resolved, so a run's opt-in
never depends on what the default happened to be on the day it was resumed;
a run started before the marker existed reads as the current default. The
marker in the *config* dir is the immutable opt-in; a separate
`auto-resume.json` in the *run* dir holds mutable guard state, so the
operator's intent and the machine's bookkeeping cannot overwrite each other.

Execution is `doctor --fix`, driven from `cron` or a systemd timer. **There is
no new daemon.** A sweep that runs on a schedule the operator already
understands, using the same detection logic as the report-only sweep, is
easier to reason about and to switch off than a resident process with its own
lifecycle. Each pass buckets what it did — `resumed`, `skipped`, `failed`,
`waiting`, `gaveUp`, `operatorTerminated`, `recovered` — and re-checks the
dangling condition immediately before each individual resume, because the
sweep is not atomic and a run may have come back on its own since detection.

A crash loop is guarded rather than retried forever.
`AUTO_RESUME_MAX_ATTEMPTS` is `5` and `AUTO_RESUME_BACKOFF_S` is
`[30, 120, 600, 1800, 3600]` seconds, so a run that dies on startup is
retried on an escalating schedule and then stops with a readable give-up
reason recorded in its guard state. Progress resets the counter: the guard
keys on `iterationsUsed`, so a run that got further than last time is treated
as making progress and is not penalised for an earlier crash. Re-arming is a
deliberate operator act — deleting the run dir's `auto-resume.json`.

**A terminal run is never resurrected, and neither is one the operator
stopped.** Self-recovery only ever acts on the dangling condition: a
non-terminal recorded state with no container. Operator intent is recorded
*before* the loop unwinds, in `operator-termination.json`
(`OPERATOR_TERMINATION_FILE`), written by `abort()` at the moment the abort is
requested. Without it, a container killed mid-abort — `SIGKILL`, a forced
stop, a host reboot — leaves a run dir indistinguishable from a crash, and the
sweep would helpfully restart the job the operator just killed. The marker
makes that impossible, and such runs land in the `operatorTerminated` bucket.
The refusal asks `is_operator_termination()`, not "does the file exist": a
**self-inflicted** termination (§4.6) is an ordinary zombie from here on and is
resumed like any other, which is what makes the agent accidentally killing its
own supervisor a recoverable event rather than a permanent one.

## 9. HTTP API

Every engine capability is an HTTP endpoint. The CLI and the hub are clients
of this API and have no privileged side channel into a running job, which is
what makes a third client — a script, a CI step, `curl` — a first-class
consumer rather than an afterthought.

### 9.1 Transport and auth

The engine serves FastAPI under `uvicorn` inside the job's container
(`src/ralphd/engine/main.py`). The port is `RALPHD_PORT`, default `7777`; the
bind address is `RALPHD_BIND`, default `0.0.0.0`. That default is safe under the
normal deployment, where the container's network namespace is its own and only
published ports are reachable, but the argument fails under host networking —
there is no port-publish boundary and `0.0.0.0` would expose the API on every
host interface — so the host side sets `RALPHD_BIND` explicitly to the address
the operator asked for.

`RALPHD_PORT=0` asks the kernel for the port: the engine binds and listens on an
ephemeral port itself (on `RALPHD_BIND`) and serves the API on that socket, so a
caller never probes for a free port and races other processes for it. The
bound port is reported in the run dir's `api.port` file, decimal digits and a
newline, written atomically once the socket is listening and never before. The
engine writes the file for every port it binds, a fixed `RALPHD_PORT` included,
so it is always the port serving. Each start removes the previous start's file
first, so a fixed port the engine cannot bind (another process already holds
it) leaves no `api.port` at all.

Authentication is a bearer token. `api_token` on `JobConfig` (settable via
`RALPHD_API_TOKEN`) enables one middleware check:

```python
if cfg.api_token and request.url.path != "/healthz":
    if request.headers.get("authorization", "") != f"Bearer {cfg.api_token}":
        return JSONResponse({"title": "unauthorized", "status": 401},
                            status_code=401)
```

`GET /healthz` is the single exemption, so a container health probe never
needs the job's credential. When `api_token` is unset the API is unauthenticated
and relies entirely on the network boundary. The token is excluded from
`JobConfig.effective()` and therefore from `GET /config`.

`GET /version` returns `{"ralphd": <version>, "api": <API_VERSION>}` —
`API_VERSION` is currently `1`. A client that needs to know whether a field
exists asks this route rather than probing.

### 9.2 Endpoints

| method | path | purpose |
|---|---|---|
| `GET` | `/healthz` | liveness; auth-exempt; `{"ok": true}` |
| `GET` | `/version` | engine version and API version |
| `GET` | `/status` | the whole run state — see §9.3 |
| `GET` | `/tasks` | the task list as recorded on disk, plus the `tasksStale`/`tasksSource` read contract (§5.3) |
| `GET` | `/prd` | the PRD as markdown; `?original=true` for the pre-composite text; `404` when absent |
| `GET` | `/notes` | the run's accumulated notes as markdown |
| `GET` | `/tasks/{task_id}/status-ruling` | read-only: would an operator status ruling `?status=S` (with optional `?reason=`) be refused now? `{taskId, status, authoritative, found, current, allowed, reason}` from the engine's own record and the same legality check the applier uses; `found` is `false` for an unknown id; `422` for a status an operator may not rule; `503` when the engine cannot read its own record current (never a decision from a last-good copy, and no cache write) |
| `GET` | `/iterations` | every iteration's `meta.json`, in order |
| `GET` | `/iterations/{n}` | one iteration's `meta.json`; `404` when unknown |
| `GET` | `/iterations/{n}/output` | that iteration's raw NDJSON transcript; `?tail=N`, `?follow=true`; `404` when it has no transcript |
| `GET` | `/logs` | the merged transcript across all iterations; `?tail=N`, `?follow=true` — see §9.4 |
| `GET` | `/events` | SSE event stream; `?since=<id>` replays from after that id |
| `GET` | `/artifacts` | every artifact as `{path, size}` |
| `GET` | `/artifacts/{path}` | one artifact's bytes; `404` outside the artifacts root |
| `GET` | `/config` | effective config, redacted |
| `PATCH` | `/config/budget` | raise or lower the iteration budget of a live run |
| `GET` | `/config/prompts` | every phase prompt name with its effective source |
| `PUT` | `/config/prompts/{name}` | override one phase prompt; `204` |
| `GET` | `/config/skills` | skill inventory as `{name, origin, fileCount}` |
| `GET` | `/config/skills/{name}` | one skill as a tar archive; `404` when unknown |
| `PUT` | `/config/skills/{name}` | install or replace one skill from a tar body; `204` |
| `DELETE` | `/config/skills/{name}` | tombstone one skill; `204`; `404` when unknown |
| `GET` | `/config/creds` | credential inventory as `{name, size, mtime}` — never values |
| `GET` | `/config/creds/{name}` | one credential's bytes; `404` when unknown |
| `PUT` | `/config/creds/{name}` | install or replace one credential; `204` |
| `DELETE` | `/config/creds/{name}` | tombstone one credential; `204`; `404` when unknown |
| `PUT` | `/config/llm` | mid-run endpoint or key rotation: `{"env": {...}, "pi": {...}}`; `204` |
| `POST` | `/steering` | queue a steering message; `202` with the written filename |
| `GET` | `/steering` | every steering file with a `consumed` flag |
| `POST` | `/rule` | record an operator RULING keyed to a rejection signature (task 013, requirement A.2, #224); `202` with the written filename; it releases no park -- see §4.6 |
| `POST` | `/answer` | answer the findings question an `awaiting_input` run is parked on (v0.36 requirement C): body `{waive, accept, cureRounds, approaches, note, name}`, all optional; `200` with the outcome record, `409` when the run is not `awaiting_input` or the answer cannot apply (`K = 0` with no approach left, `K >= 1` with an accepted `curable: false` finding), `422` for a malformed answer -- see §4.1 and §10.4 |
| `POST` | `/reopen` | apply every recorded `ralphctl amend --reopen` ruling the engine has not yet decided on (v0.42 B.3): no body; `200` with `{"decided": [{file, taskId, applied, previous, reason}]}` (empty when there was nothing to apply), `409` when the job has finished. A `failed` or `petitioned` task goes `pending` with the ruling as its criteria and a `dead_end`/`petition_hold` park that names it is released; any other status is refused with `amendment.refused` (see docs/api.md) |
| `POST` | `/interrupt` | signal the running iteration, optionally queueing a message first |
| `POST` | `/tasks/{task_id}/undefer` | release a deferred task now: `200` once the release is queued and the loop's wake bell is rung; the loop thread applies it (§4.5) |
| `POST` | `/pause` | stop at the next iteration boundary |
| `POST` | `/resume` | release an operator pause |
| `POST` | `/retry` | wake an infra backoff wait now — see §8.5 |
| `POST` | `/abort` | terminate the run, with an optional `reason` |
| `POST` | `/shutdown` | exit the engine process; only once the job is terminal |

`GET /config` returns `JobConfig.effective()` plus prompt sources, skills as
`{name, origin}`, credential *names* only, and `llmEnvKeys` — the sorted key
names of the LLM env overrides. **No credential value and no LLM env value is
ever served**, by any route, at any verbosity.

`PATCH /config/budget` takes `{"iterations": "+10"}` to top up or
`{"iterations": 40}` to set absolutely. The new value is live at the next
iteration boundary, since the loop reads the budget every turn, and is
immediately visible as `iterationsBudget` in `/status` and
`budgets.iterations` in `/config`. It emits `budget_changed` with the previous
value, the delta and the usage at the time. It is a live-engine change to
`/config/job.yaml` (read-only, so the engine cannot rewrite it there) that
persists across a resume anyway: a fresh container's own startup seeds
`cfg.iterations` from `max(status.json's iterationsBudget, job.yaml's
iterations)` (task 010, #51), so a plain `resume` with no flags already
carries a live top-up forward; `resume --iterations +N` (task 011) adds to
that same effective number rather than to job.yaml's alone, only needed to
add *more*. Two rejections are specified: `422` when `iterations` is missing or
unparseable, and `409` when the requested value is below
`iterations_used_charged`, because a budget may be set to current usage or
above but never retroactively below what has already been spent.

`PATCH /config/budget` also takes a `curePassCeiling` key (`ralphctl budget
<run-id> --cure-passes +N|N`), the SAME `"+N"`/absolute grammar, setting the
CURRENT approach's cure-round allowance, which review (`curePasses`) and the
peer verdict gate (`gateCurePasses`) draw on together (per approach, v0.36
requirement C.2). The top-up lands on the current approach only
(`cureRoundTopUps`); a later approach starts at `cure_pass_ceiling`. `409`
when the resolved value is below the rounds the current approach already
spent. It is disk-backed, so it PERSISTS across a resume -- unlike
`maxApproaches`/`iterationTimeoutS`/the job deadline (#94 (c)+(d)), which are
process-only and revert on a plain resume.

`PATCH /config/budget` also takes a `rateLimitMaxWaitS` key (`ralphctl budget
<run-id> --rate-limit-wait +N|N`), the same grammar in seconds, setting
`rate_limit_max_wait_s`, the ceiling on the run's total rate-limit waiting
(§8.4). It is read before the next rate-limit wait starts, answered with
`rateLimitMaxWaitS` and `previousRateLimitMaxWaitS`, audited by
`budget_changed`, and `422` when unparseable. It persists across a resume like
`curePassCeiling`: status.json's `rateLimitMaxWaitS` is seeded at startup when it
is above job.yaml's `rate_limit_max_wait_s` (`main._seed_rate_limit_max_wait`).

`POST /shutdown` inverts the usual guard: it answers `409` **while the job is
still running** ("abort first") and succeeds only once the state is terminal.
It emits a log event and schedules `SIGTERM` to its own process shortly after
responding, so the client gets an answer rather than a dropped connection.

`POST /abort` calls `resume()` immediately after recording the abort, so a
*paused* or parked (`awaiting_input`) run is unblocked and can actually wind
down rather than sitting in a pause the operator can no longer see the point of.
The release is complete with that one request (v0.42 B.4): once an abort is
recorded, no boundary parks again (`_gate` returns at once, a dead-end park is
not raised), the worker loop and `_step_paused` take the tail instead of
dispatching or carrying out an answer or timeout outcome, and the run ends
`aborted` with `termination.class: operator`. The engine process exits normally
and `resume` stays eligible.

### 9.3 Status payload

`GET /status` is *the* wire contract. Every other surface — terminal, browser,
script — renders this document, so anything true about a run has to be
expressible here.

The route reads `status.json` and then guarantees three things about the
result:

- `health` defaults to `"ok"` and `infraWait` to `null`;
- `reflect` defaults to `null`, meaning "no reflect iteration has finished";
- `maxApproaches`, `model` and `modelRaw` default to `null`, so a pre-v0.6 run
  dir yields an explicit "not known for this run" rather than a denominator or a
  model id guessed in from the live config;
- `tasks` is replaced with computed counts via `task_counts()`, carrying
  `tasksStale`/`tasksSource` beside them (§5.3), and `steering`
  with `{"pending": N, "consumed": N}`.

**The absence of a field is never a third case a consumer has to handle.** A
run dir written before a field existed, or one whose loop has not started yet,
still produces the same shape, so a client can read `status.health` without a
null guard and `status.reflect` without distinguishing "reflect is off" from
"this engine does not report reflect". `task_counts()` is shared with the
host-side on-disk fallback in `src/ralphd/engine/state.py`, so the counts a
dangling run shows (§8.7) are computed by the same code as the counts a live
engine serves.

The resilience-specific fields are `health`, `infraWait` and `infraWaitTotalS`
(§8.4), `deadlineAt` (extended by every infra wait), `reflect`
(`{ok, error, endedAt}`), and `iterationsUsed`, which publishes the *charged*
figure — raw attempts minus infra refunds (`iterations_used_charged`), which is
also the figure `PATCH /config/budget` validates against, so the number an
operator reads is the number the engine enforces.

### 9.4 Streaming logs

A run's transcript is not one file. It is `iterations/NNNN/output.jsonl` per
iteration, and the rendered log is those transcripts concatenated in iteration
order with a synthesized boundary line around each one.
`src/ralphd/log_merge.py` is the single implementation of that merge, imported
by the engine for the snapshot half of `GET /logs` and called directly by
host-side readers against the run dir. Both paths therefore emit
byte-identical lines for the same run dir. This is why a transcript is
readable after the container is gone: reading a run's logs is a function of
the run dir, not a service the container provides.

The boundary line has `"type": "ralphd.iteration"` and `"event": "start"` or
`"end"`, carrying the iteration number, phase, model, approach and start time;
the `end` form adds `exitCode`, `error`, `usage` and `endedAt`. It is never
written to disk — it is derived from `meta.json` so a reader can tell iterations
apart in a flat stream. An iteration with no readable `meta.json` is skipped,
because it is either being created right now or was truncated by a crash, and
the `end` boundary appears only once `endedAt` is recorded, so a live iteration
renders open-ended rather than falsely closed. `?tail=N` counts *transcript*
lines only and keeps whatever boundaries fall inside that window. A run dir with
no transcripts at all renders `(no transcript yet)`.

`?follow=true` replays the (possibly tail-limited) snapshot and then continues
live from where that snapshot's *true, untailed* end was — the byte offset of
the last iteration's `output.jsonl` at snapshot time, plus whether that
iteration had already ended. That end is read in the same step as the snapshot,
not after the replay has been read by the client, so an iteration that runs while
a slow client is still reading the replay is streamed, never taken as part of the
snapshot. Anchoring on the untailed end is what stops a
`tail`ed follow from re-emitting or skipping lines at the handover. From there
the follower walks forward: emit the `start` boundary for an iteration it has
not opened, stream new bytes as they land, emit the `end` boundary once
`endedAt` appears, move on. It breaks only when there is no further iteration
directory *and* the job is terminal.

Scrubbing is applied again at serving time on top of the write-time scrub, so a
value only *recognised* as a secret after a transcript line was written — a
credential added mid-run whose literal value an earlier iteration echoed — is
still redacted on the way out. Host-side readers pass no scrubber and get the
bytes as written.

`GET /events` is Server-Sent Events over `events.jsonl`, with one frame per
event carrying `id`, `event` (the event type) and the whole event as `data`,
plus a comment keepalive every second so an idle stream is not mistaken for a
dead one. Ids are monotonic and the file is append-only *across resumes*, so
`?since=<id>` is a reliable resume point and a follower can reconcile a
restarted run against a log it already has. That append-only property is also
why a run's move to `running` is emitted as a `state` event unconditionally,
not only on resume: otherwise a resumed run's log would still end on the
previous episode's terminal `state` event.

That sets up the one rule a naive follower gets wrong. A terminal `state` event
in an append-only log is not proof that the run is over: a resumed run's log
contains the *previous* episode's terminal event followed by a fresh `running`.
**A terminal event ends a follow only when it is the log's last event and the
engine is not live.** Both halves are necessary — without the "last event" test,
replaying history closes the stream at the first historical terminal marker;
without the liveness test, a race between the terminal event and the engine's
actual exit closes a stream that is about to produce more. A historical terminal
marker can therefore never close a live follow.

The `exhausted` hold is the one ending no follower can wait for: it is not
terminal (a resume revives it), so no client closes on it, yet its engine
process exits at once. The API therefore ends the `/events` stream itself,
after the last event, when this process's job finished in `exhausted`; an open
reader would otherwise hold the engine's graceful shutdown up forever while
waiting for the engine to go away. `start --no-detach` then reads the held
run's `status.json`, finds no verdict, and exits `1`.

### 9.5 Errors

Errors are `application/problem+json`. `problem()` builds
`{"title", "status", "detail"}`, with `detail` carrying the actionable half —
what to do instead, not merely what went wrong. The auth middleware returns
the same shape with `title: "unauthorized"`.

| status | when |
|---|---|
| `401` | a token is configured and the `Authorization` header does not match; every path except `/healthz` |
| `404` | a named iteration, artifact, skill, credential or PRD does not exist, including a path that escapes the artifacts root |
| `409` | the request is well-formed but the run is in the wrong state for it |
| `422` | the body is missing, empty, or semantically invalid |

`204` is the success code for every write that has nothing to return: prompt,
skill, credential and LLM-config mutations. `202` is `POST /steering`'s, since
a steering message is queued for the next iteration boundary rather than
applied on the spot.

The `409` cases are worth enumerating, because each one distinguishes an
operation that would be a no-op from one that would be a lie:

| route | `409` condition |
|---|---|
| `POST /steering` | the job is finished; steering has no effect |
| `POST /rule` | the job is finished; a ruling has no effect |
| `POST /interrupt` | no iteration is running, so no signal was delivered |
| `POST /tasks/{task_id}/undefer` | the job is finished (checked before anything is queued), or the task is not deferred (it carries neither `deferredUntil` nor an `untilTasks` deferral, `deferredBehind`; the message says the task is not deferred); an unknown task is `404` |
| `POST /pause` | the job is finished |
| `POST /retry` | the job is finished, or the run is not in an infra backoff wait |
| `POST /abort` | the job is already finished |
| `POST /shutdown` | the job is still running |
| `PATCH /config/budget` | the job is finished, or the value is below iterations already used |

`POST /interrupt` returning `409` rather than `200` matters to §8.2: an
interrupt that reached nothing changes no iteration's outcome, and must not be
recorded as operator intent, because doing so would shield the *next*
iteration's failure from infra retry.
## 10. ralphctl

`ralphctl` is the host-side control surface: one command that starts job
containers, follows them, steers them, and reads their run dirs. It lives in
`src/ralphd/cli/` — `main.py` (the parser and every command), plus
`log_render.py` for the transcript, `ui_server.py` for the hub (§11),
`image.py` for the job-image hash, `patch.py` for reading a reflect phase's
proposed diff, `versions.py` for the one dotted-version comparison,
`callbacks_store.py` for the callbacks directory (§3.3),
`callbacks_reader.py` for what of a run's record wakes a callback, and
`llm_profiles.py` for the profiles — on
the standard library alone
(`argparse`, `urllib.request`, `json`, `subprocess`, plus `yaml` for the
registry config) — no HTTP client library, no curses dependency, no framework.
It also reuses the engine's own reader/formatter helpers (`engine/state.py`)
rather than restating them, which is why a run dir renders identically in the
terminal and in the browser.
That keeps `pipx install ralphd` small on a machine that only ever *drives*
jobs; the server dependencies stay on the engine side of the same wheel,
inside the job image.

Everything `ralphctl` knows lives in two places: the **registry** on disk
(`~/.ralphd`, or `$RALPHD_REGISTRY`), holding `runs/<run-id>/` and
`configs/<run-id>/`; and the **run's container API**, at the `apiUrl` recorded
in `runs/<run-id>/host.json`, authenticated with `runs/<run-id>/.api-token`
when one exists. Commands that report history read the run dir; commands that
change a live job's behaviour call the API; several do both in that order of
preference — ask the engine, fall back to disk when the container is gone
(§10.3, §10.5).

Two global flags exist, and only two: `--version` and `--json`. There is no
global `--registry` (use `RALPHD_REGISTRY`), `--quiet` or `--yes`. A
subcommand is mandatory.

### 10.1 Command surface

| command | what it does |
|---------|--------------|
| `start` | launch a new job container from a PRD (and optional template) |
| `runs` | list every run in the registry as a table, newest first |
| `status <id>` | one-screen state of a run: state, verdict, phase, approach, tasks, usage |
| `tasks <id>` | the run's task list with per-task status |
| `watch <id>` | follow the run's `events.jsonl` stream until its real terminus |
| `interrupt <id>` | SIGINT the current iteration, adding no guidance |
| `pause <id>` | hold the loop at the next iteration boundary |
| `unpause <id>` | release an operator pause |
| `resume <id>` | start a fresh container over an existing run dir |
| `logs <id>` | the agent transcript, pretty-rendered, tail- and follow-capable |
| `iteration <id> <n>` | one iteration's own story: phase, timing, exit reason, its tokens and cost, its transcript |
| `fault <id>` | why the run is (or last was) in trouble: class, matched signature, retry ladder, outage budget |
| `cost <id>` | what the run spent, per phase and per approach, with priced, derived and unavailable money labelled |
| `docs <id> [name]` | the run's state documents: notes, review findings, composite PRD, the redacted effective job config |
| `skills <id> …` | `ls`/`get`/`add`/`rm` skills on a live job; `skills install` (no run id) places the shipped operator skill on this machine |
| `creds <id> …` | `ls`/`get`/`add`/`rm` runtime credentials on a live job |
| `prompts <id> …` | `ls`/`set` phase prompt overrides on a live job |
| `llm …` | `profiles`/`show`/`test` LLM profiles on the host |
| `steer <id> [msg]` | queue operator guidance for the next iteration, or `--list` what has been queued |
| `rule <id> --file <path>` | record an operator ruling (task 013, requirement A.2, #224), reaching both review and verify, keyed to the rejection signature not a task id; it releases no park |
| `answer <id> [--waive F1...] [--cure-rounds K] [--note-file <path>]` | answer the findings question an `awaiting_input` run is parked on (v0.36 requirement C): waive or accept each finding, then more cure rounds or the next approach |
| `amend <id> <task> <text>` | record an operator ruling review must honour (waiver/replacement of a task's criteria), or `--list` what's recorded |
| `retry <id>` | wake a degraded run out of its infra backoff wait immediately |
| `undefer <id> <task>` | release a deferred task now instead of waiting out its `deferredUntil` |
| `budget <id> <+N\|N>` | change a running job's iteration budget in flight; `--spend HAT=+USD\|USD\|none` / `--spend-approach` change its spend caps (#321) |
| `abort <id>` | terminate the job, recording state `aborted` |
| `stop <id>` | shut down and remove an idle finished container |
| `rm <id>` | delete a run's registry dir (`--force` stops a leftover container first) |
| `repair <id>` | diagnose (or, guarded, patch) an inconsistent run dir |
| `artifacts <id> …` | `ls`/`pull` the run's artifacts straight off disk |
| `router <id> [ls\|show] [N]` | this run's router calls: which legal edge the router picked for an ambiguous state, and its own cost/tokens -- never a work iteration |
| `suggestions <id> …` | `show` a finished run's reflection diff and exactly what it would touch, and `apply` it to a checkout on an explicit `--yes`; a subset by file with `--only PATH`; refused while a live run is executing that tree, and while another run's diff also fits the same file (`--ignore-conflicts` picks this one) |
| `doctor` | preflight the host, report strays and zombies, optionally recover |
| `config get\|set` | registry-wide defaults in `<registry>/config.yaml` |
| `ui` | serve the local web hub in the foreground (§11) |

`status`, `tasks`, `watch`, `interrupt`, `pause` and `unpause` are registered
from one loop and therefore take exactly one argument — the run id — and
nothing else. These are the six commands typed most often, and none of them
has an option worth remembering.

**Rotating a live job's model is not in this set.** `llm` reads the host's
profiles — `profiles`, `show`, `test` — and nothing more: a profile decides how
a *new* container is wired (§7), so changing one has no effect on a running job,
and the way to move a run onto a different route is `abort`/`resume` (or
`prompts set`/`steer` for the work itself). The three hot-swap verbs are
`skills`, `creds` and `prompts`, because those are the inputs an iteration
re-reads at its next boundary.

**Four of these commands read nothing but the run dir** — `iteration`, `fault`,
`cost` and `docs`, the detail surfaces of §10.5. They never call the API, not
even when the container is up, because everything they render (`meta.json`, the
transcript, `status.json`'s fault and usage blocks, the run's own prose) is
written by the engine atomically, so the run dir is authoritative for a live job
and a long-dead one alike. There is therefore no live/snapshot distinction to
report and no notice to print.

`logsf <id>` is an alias for `logs <id> --follow`, and `logs <id> -100`,
`-100f` and `-f` are tail-style shorthands. Argparse cannot parse a bare
`-100` token, so `_preprocess_logs_argv` rewrites all four forms into
`--tail`/`--follow` before the parser sees the command line; anything
unrecognized is passed through untouched so argparse's own
"unrecognized arguments" error still fires.

### 10.2 Starting and resuming a job

`ralphctl start` resolves the job's configuration on the host, writes it into
`<registry>/configs/<run-id>/`, then execs one `docker run`. By default it
detaches: it prints the run id, the short container id and the API URL, and
returns immediately.

| flag | default | meaning |
|------|---------|---------|
| `--prd FILE` | required unless `--template` supplies one | PRD markdown; `-` reads stdin |
| `--template NAME` | none | job defaults + optional `prd.md`/skills/creds from `<registry>/templates/<name>/` |
| `--workspace DIR[:NAME]` | none (internal workspace) | host dir mounted at `/workspace`; repeatable, and every one needs `:NAME` once there is more than one |
| `--run-id ID` | derived | explicit run id; refuses an id that already exists |
| `--iterations N` | `25` | iteration budget |
| `--max-approaches N` | `3` | distinct approaches before the job gives up |
| `--vigilant` | off | stricter review posture |
| `--peer-plan-review` | off | opt-in peer plan-review gate (PRD requirement K, #101): a peer model approves or objects to the plan before work starts; `JobConfig.peer_plan_review`, unset stays out of `job.yaml` entirely so the engine's own default applies |
| `--peer-verdict-gate` | off | opt-in, genuinely blind peer verdict gate (PRD requirement L, #101): a second peer model re-verifies completed work before terminal success; `JobConfig.peer_verdict_gate`, same unset-stays-out-of-`job.yaml` shape as `--peer-plan-review` above |
| `--mid-plan-review` | off | opt-in mid-plan review episode (PRD requirement K.2, #169): once per approach, once a declared fraction of the plan has already validated, run one review episode scoped to those requirements, opening cure tasks from its findings through the existing cure machinery; `JobConfig.mid_plan_review`, same unset-stays-out-of-`job.yaml` shape as `--peer-plan-review` above; v0.43 A.5: ignored on a phased plan (one that declares `phases`): `_mid_plan_review_due` is false and the episode never runs, because the phase review judges the same work and both could charge a cure round -- the engine emits `mid_plan_review.suppressed_phased` once per phased approach, with the flag on or off, once across a restart; phase reviews, the final review and their peer gates are unchanged |
| `--confirm-last-cure-pass` | off | v0.43 A.8: ask the operator before the last cure round (`JobConfig.confirm_last_cure_pass`, job.yaml `confirm_last_cure_pass`, `GET /config` `flags.confirmLastCurePass`; same unset-stays-out-of-`job.yaml` shape as `--mid-plan-review`, no `resume` equivalent). A review or peer-gate rejection at phase or final scope that the rejection ladder (§4.3) would cure parks in `awaiting_input` (`inputQuestion.trigger: last_cure_pass`, event `input.parked`) when exactly one round is left of the approach's live allowance after the shared usage (`curePasses` plus `gateCurePasses`); the question names the blocking findings and says this is the last round. Steps 1-4 of the ladder run first, so a waiver, an escalation, an incurable finding, a spent allowance and a spent budget are unchanged; a mid-plan review and a run with `operator_input_needed_pause: false` are never intercepted. An `answer` with no `--cure-rounds` (and no `--approaches`), or the input timeout (`cure_now`), starts that round and grants none; `--cure-rounds K` keeps its meaning (the grant is applied before the allowance is checked); a waiver or replan answer, `amend` and abort work as at any park; the hub's cure action sends no number of rounds. The allowance is read again at the answer and at the timeout: when a budget change while parked left no round, the question is replaced by the ordinary spent-rounds park (`trigger: cure_rounds_spent`, a fresh `parkedAt` and expiry) and a no-number answer is refused (`409`) naming it |
| `--pre-review-gate CMD` | unset | v0.43 A.3: the project's own strict gate before the confirmation review (`JobConfig.pre_review_gate_cmd`, job.yaml `pre_review_gate_cmd`, `GET /config` `flags.preReviewGateCmd`; same unset-stays-out-of-`job.yaml` shape as `--on-complete-cmd`, no `resume` equivalent). The engine runs `CMD` (`/bin/sh -c`, in the workspace, as the agent user with the agent's scrubbed environment) once a granted cure pass of the final review, a phase review or the peer verdict gate has settled -- its cure tasks and their replacements `validated` in vigilant mode, `completed` otherwise; a reopened sweep and a retake are not waited for -- at the top of the worker pass. Until the episode ends, the pass's reopened sweep, retake and evidence record, every sweep task, a phase review that would be dispatched first and the confirmation review are held. A cure left `failed` with nothing to replace it never settles: no gate is run past it and neither the confirmation review, a phase review nor held work is dispatched; the pass parks like an unreachable plan, naming the cure, until the plan is repaired (an accepted replacement validated in vigilant mode, completed otherwise) and the gate then runs. A replacement that depends, directly or through other tasks, on a different cure left `failed` (or `skipped`) with nothing in its place cannot move either, so the pass parks on that cure, again after an answer that left the plan as it was, and the gate runs once after a repair lets every survivor settle. An edge an `untilTasks` deferral added does not count while that deferral has a release of its own (a `deferredUntil` bound or an `until.cmd` poll): a dead task on it parks nothing, and the gate runs once the released task settles. Timeout: the iteration cap or the job's remaining time, whichever is less; output: scrubbed by the engine's secret redaction. `pre_review_gate.passed` / `pre_review_gate.failed` carry the exit status. The first failure of a pass inserts one repair task (not a review cure; no cure pass charged) whose description carries the exit status and the last 4,000 characters of output; once the worker completes it the engine reruns the gate instead of verify, in either mode: exit 0 validates it, anything else completes it with the failure in its notes and no validation retry, inserts and parks nothing, releases the hold, and the confirmation review's prompt carries the exit status and last 4,000 characters of output under `## Pre-review gate failed`. An abort ends the gate like an iteration and a resume that finds it running runs it again. A mid-plan review and a petition remedy never run it; it is no iteration, and the gate and its repair add no cure-pass charge to the granted pass (charged its round as before); unset, nothing changes |
| `--input-timeout MINUTES` | template `input_timeout`, else registry `input_timeout_min`, else `60` | v0.36 requirement E.1: the input timeout in minutes, written to job.yaml as `input_timeout_min` (§4.5). `0` = never; a negative value exits `2` |
| `--dead-end resolve\|pause` | template `dead_end`, else `resolve` | v0.41 A (§4.6): what the run does at a dead end; written to job.yaml as `dead_end` with its source. An unknown value exits 2 naming the choices. `resume --dead-end` changes it (source `resume`); `ralphctl status` shows the value, its source and the dead end in progress |
| `--no-operator-input-needed-pause` | on (disable flag) | the rejection ladder's park (v0.36 requirement B; PRD A.1, #224): ON by default, unlike the two peer gates above -- a rejection with an incurable finding, a reviewer escalation or spent cure rounds holds in `awaiting_input` with `pauseReason: "operator_input_needed"`; turning it off resolves the park at once with its unanswered outcome (D.3: the input timeout fires at the moment of the park); `JobConfig.operator_input_needed_pause`, resolved by the `_TEMPLATE_SCALAR_FIELDS` loop (§6.7) so job.yaml always carries an explicit `true`/`false`, unlike the two peer gates. The SAME flag also gates the peer verdict gate's own mirror edge (v0.27 requirement C.1, task 008; widened by cure task 002 to every blocking-set shape): a `verdict_gate` rejection parks with `pauseReason: "verdict_gate_operator_input_needed"` when a blocking finding is incurable or the current approach's cure-round allowance (`cure_pass_ceiling` plus its top-ups, shared with review) is already spent, whether the rejection is all-curable, mixed, or all-incurable, disabled by the same flag |
| `--no-prd-brief` | on (disable flag) | v0.40.2: disables the PRD brief (§4.8) -- by default the `brief` hat summarises the PRD once per PRD content and worker, task-verify and steer prompts carry the summary; this flag (or a `job.yaml` `prd_brief: false` key) leaves them without it. `JobConfig.prd_brief`, resolved by the same `_TEMPLATE_SCALAR_FIELDS` loop as `--no-route-tasks` below, so job.yaml always carries an explicit `true`/`false`; no `resume` equivalent |
| `--no-route-tasks` | on (disable flag) | task 003 (#278 B.5): disables router-assisted task selection -- by default, once `scheduler.pending_candidates` finds 2+ runnable tasks, the router picks which one to work next; this flag (or a `job.yaml` `route_task_selection: false` key) restores `scheduler.select_next_task`'s own fully deterministic pick unconditionally. `JobConfig.route_task_selection`, resolved by the SAME `_TEMPLATE_SCALAR_FIELDS` loop as `--no-operator-input-needed-pause` above, so job.yaml always carries an explicit `true`/`false`; no `resume` equivalent -- `resume` never rewrites this key, so the value a run started with is replayed unchanged on every later resume |
| `--reflect` | off | one extra post-terminal `reflect` iteration into `artifacts/reflection/` |
| `--model REF` | unset | `pi` model ref used by any hat with no per-hat override |
| `--model-for HAT=REF` | none | per-hat model override (repeatable), e.g. `--model-for worker=amazon-bedrock/eu.anthropic.claude-sonnet-5`; merges into the job's `models:` table over the `--template`'s and the registry's own `models:`/`model_overrides:` key -- see docs/cli.md |
| `--harness-for HAT=NAME` | none | per-hat agent harness (`pi`, `claude-code` or `codex`), repeatable, e.g. `--harness-for worker=claude-code`; merges per hat into the job's `harnesses:` table (§6.2) over the `--template`'s, the registry's and the LLM profile's `harness:`; an unknown hat or harness exits `2` -- see docs/cli.md |
| `--model-for-tier HAT:TIER=REF` | none | per-hat-per-tier model override (task 004, #68), repeatable, e.g. `--model-for-tier worker:hard=amazon-bedrock/eu.anthropic.claude-opus-5`; merges rung by rung (hat AND tier) into the job's `model_tiers:` table (§4.1) over the `--template`'s and the registry's own `model_tiers:` key -- see docs/cli.md |
| `--spend-cap HAT=USD` | none | overall spend cap in USD for a hat or `total`, repeatable, e.g. `--spend-cap review=20` (#321); merges per hat into the job's `spend_caps.overall` over the `--template`'s and the registry's, recorded with source `flag`; `HAT` may also be a provider name; an unknown name, a non-positive amount, a provider no lineup model is on or an unpriceable hat or provider exits `2` (§6.2) -- see docs/cli.md |
| `--spend-cap-approach HAT=USD` | none | the same for the per-approach cap, repeatable, e.g. `--spend-cap-approach worker=5`; merges into `spend_caps.per_approach` -- see docs/cli.md |
| `--fast-model` (retired) | n/a | accepted-but-hidden (`argparse.SUPPRESS`); `cmd_start` refuses it with exit `2` naming the replacement (`models:`/`model_overrides:`, §4.1) rather than silently doing nothing |
| `--model-strategy` (retired) | n/a | same shape as `--fast-model` above -- accepted-but-hidden, refused with exit `2` naming the replacement |
| `--thinking LEVEL` | unset | `pi` thinking level |
| `--price-strategy S` | `none` | derive a cost for routes the provider does not price (or prices with an implausible zero): `aws` uses the built-in Bedrock rate table (§8.6) |
| `--notifier-url URL` | unset | endpoint the notify hat tool POSTs operator updates to (PRD requirement B.2, #197); written to `job.yaml` as `notifier_url` (§10.2 precedence: `RALPHD_NOTIFIER_URL` beats it; without the flag a `--template`'s own `notifier_url:` key (§6.7) or a hand-set key in the run's own `job.yaml` still reaches it; unset means unconfigured) |
| `--review-clone-protocol PATH` | unset | workspace-relative executable the `review` and `verdict_gate` hats run inside their disposable clone to prove the clone is measuring itself, in place of the prompts' Python `pip install -e .` / `__file__` recipe (#208); written to `job.yaml` as `review_clone_protocol` (so `resume` replays it), and reachable without the flag via a `--template`'s own key (§6.7) or a hand-set key in the run's own `job.yaml`. Rendered to every hat as the `## Disposable-clone protocol (operator-authorized)` block; the engine neither runs nor validates it. Unset leaves the prompts' Python recipe in force, which a product with no `pyproject.toml` cannot satisfy |
| `--llm PROFILE` | `host` | `host`, `none`, or a name under `<registry>/llm-profiles/` |
| `--billing-payer TEXT` | the profile's `billing.payer` | who pays for the run's tokens (#298), written into job.yaml's `billing` (§6.2); falls back to the profile's `billing:` (the registry `config.yaml` `billing:` for `host`), then the profile name. Blank, or given with `--llm none`, exits `2` |
| `--billing-basis B` | the profile's `billing.basis`, else `metered` | `metered\|subscription\|chargeback\|free` (#298); a basis the `claude-code` harness contradicts, `subscription` on a `codex` profile (`--billing-basis 'subscription' contradicts harness 'codex'`), or the flag with `--llm none`, exits `2` |
| `--llm-env KEY=VAL` | none | extra env for the LLM wiring; repeatable |
| `--llm-header 'Name: value'` | none | set this HTTP header on every provider of the resolved pi config (`Name=value` also accepted; repeatable; a same-named header the profile already carries is overridden, others are kept; `${env:}`/`${file:}`/`${cmd:}` resolve on the host, task 044, #177) |
| `--forward-env NAME\|PREFIX_*` | none | forward host env var(s) by name or prefix; repeatable |
| `--env KEY=VAL` | none | plain container env; repeatable |
| `--skills DIR` | none | skill dir (or a dir of them); repeatable |
| `--creds DIR` | none | copy `*.env`, `*.vars` and recognized extras into the job's creds |
| `--allow-docker` | off | mount the host docker socket — root-equivalent host access; recorded on/off in `<config-dir>/docker-access.json` so every resume and auto-resume re-applies it (#297, §13.2) |
| `--image REF` | built `ralphd:<hash>`, or `$RALPHD_IMAGE` | pin a finished job image and run it as-is, hashing and building nothing (§3.2) |
| `--base-image REF` | none | build the job image *on top of* this image: it only has to carry your toolchain, ralphd layers the engine and `pi` onto it and runs the derived `ralphd-derived:<hash>`. Mutually exclusive with `--image` |
| `--dockerfile PATH` | none | build this Dockerfile (its own directory is the build context) into that base image instead of naming one that already exists; recorded in `job.yaml` and replayed by `resume` |
| `--on-complete idle\|exit` | `exit` | keep the container idling after completion, or tear it down |
| `--on-complete-cmd CMD` | none | in-container shell hook run once on reaching a terminal state |
| `--timeout MINUTES` | `480` | whole-job wall-clock budget |
| `--iteration-timeout MINUTES` | `45` | per-iteration wall-clock budget |
| `--infra-outage-budget SECONDS` | engine default `14400` (4h) | how long one LLM-endpoint outage may be ridden out |
| `--auto-resume` / `--no-auto-resume` | on (§8.8) | opt this run in to or out of `doctor --fix` self-recovery |
| `--port N` | free ephemeral port | host port for the run's API; a ralphctl-chosen port that docker reports as already taken is replaced by a fresh one (up to five tries), an explicit one never |
| `--api-bind ADDR` | `127.0.0.1` | address the API is published on |
| `--network NET` | none (default bridge) | docker network; `host` shares the host netns |
| `--api-token VALUE\|auto` | none | bearer token for the run's API; `auto` generates one |
| `--no-detach` | detached | follow the event stream to completion in the foreground |

`--fast-model` and `--model-strategy` are retired (task 006): both are still
accepted by the parser (hidden from `--help`) so `cmd_start` can refuse them
with exit `2` and a message naming the replacement (a job.yaml `models:`/
`model_overrides:` table, §4.1) rather than silently doing nothing with the
value.

Timeouts are integers in **minutes**; there is no duration-string syntax.
`--infra-outage-budget` is the one exception, in seconds, because it is a
retry budget rather than a work budget and is tuned against how long a
gateway outage plausibly lasts.

**Scalar job settings resolve through one fixed precedence chain:** an
explicit CLI flag, then the `--template`'s `job.yaml`, then the registry-wide
default in `<registry>/config.yaml` (`ralphctl config set`), then the
hardcoded default in the table above. Only `image`, `base_image`, `dockerfile`,
`on_complete`, `default_llm_profile` (feeding `--llm`), `network`, `auto_resume`,
`price_strategy`, `model`, `thinking` and `input_timeout_min` — eleven
keys — have a registry-wide layer; the rest skip straight from
template to hardcoded default. Every flag defaults to `None` in the parser
rather than to its real value, so "not given" stays distinguishable from
"given the value the default happens to be" and the chain can be applied
honestly. The image flags are the one place where the *level* wins whole
rather than the key: `--dockerfile`, `--base-image` and `--image` are three
answers to one question, so the most specific level that answers it at all
settles all three (§3.2).

`--no-detach` turns `start` into a blocking call: it follows the event stream
and, on the terminal event, reads the job's status one last time, exiting `0`
for any final supervisor verdict (`verified`, `unverified`, `unreviewed`): the
exit code says the supervisor finished and its verdict was read, and the
verdict itself is in the streamed events and the run's status. That final read
falls back to `status.json` on disk, because `on-complete exit` tears the API
down the instant it emits the terminal event and a fresh connection can lose
the race. Whatever the API does at that moment (refused, reset, an error
status, a truncated or unparseable answer) the verdict is the persisted one, so
a job with a final verdict exits `0` even when the API was gone. A source the
CLI cannot read reports no verdict, it never raises: a `status.json` that is
missing, not UTF-8, not JSON, not an object or not a file at all, and an event
stream that breaks mid-line, all lead to the same rule. When neither the API
nor a readable `status.json` reports a verdict there is nothing to read (a run
held `exhausted` carries none yet): the exit is `1` and the message names the
run directory, never a traceback. `resume --no-detach` follows the
same rule.

`ralphctl resume <id>` starts a fresh container over an existing run dir. The
engine detects the pre-existing `tasks.json` and completed iterations at
startup and continues the job rather than re-planning, so `resume`'s whole job
is to reproduce `start`'s docker wiring for the *same* run:

- the run dir and config dir mounts — the PRD, `job.yaml`, staged creds,
  skills and `pi` config are already there and are reused as-is;
- the workspace mount(s), read back from `host.json` (`workspace` for a
  single unnamed mount, `workspaces` as name→path for the multi-repo case),
  so `resume` never needs a `--workspace` flag of its own;
- the recorded `.api-token`, so a client-side token keeps working against the
  new container;
- the LLM wiring resolved at `start` time, replayed from
  `<config-dir>/llm-wiring.json` (mode `0600`);
- the `--forward-env`/`--llm-env`/`--env` pairs resolved at `start` time,
  replayed from `<config-dir>/env-wiring.json` (mode `0600`) in the exact
  order they were applied, `llm-wiring.json` first and a later duplicate name
  winning — matching `start`'s own precedence.

**Wiring is replayed, never re-derived.** A job whose credentials arrived via
`--forward-env 'AWS_*'` resumes with the values the shell held at `start`
time, regardless of what the resuming shell has — or lacks. That is the
difference between a recovery that works from a cron job at 04:00 and one that
only works from the terminal that happened to start the run. `resume`
therefore has no env-wiring flags of its own; `ralphctl repair --env KEY=VAL`
is the supported way to correct a recorded value.

`resume` recomputes only what must change for a new container: a fresh port
(`--port`, else a free ephemeral one), `--api-bind`, `--network` (defaulting
to the network recorded at start time), docker access (the run's recorded
value unless `--allow-docker`/`--no-allow-docker` is passed and re-recorded;
§13.2), and the
budget — `--iterations +10` tops it up in `job.yaml` before the container
starts, a bare `--iterations 30` sets it absolutely, omitting it continues
with whatever remains. It refuses a run whose container is currently running
(exit `5`), because a live engine already holds that run dir's lock; a
container that merely *exited* is `docker rm -f`'d first to free the
`ralphd-<run-id>` name.

**The image is reproduced, not re-resolved.** A resume must not swap the engine
out from under a half-finished run, so it ranks `--image <ref>` first (an
explicit pin, as everywhere else), then **the image this run started on**, read
from its own run state — by reference while that reference still names the
recorded image id, by the recorded id once a mutable tag has moved. Only when
that image is genuinely gone from the daemon does it replay the run's own
`base_image:`/`dockerfile:` recipe from `job.yaml`, rebuilding it if it now
means something else, and only a run dir that recorded neither falls back to the
default reference. Every step down from the recorded image is a warning on
stderr naming what could not be reproduced; none of them refuses the resume
(§3.2).

**A resumed run always appends an explicit `running` state event.** The engine
emits it unconditionally at startup (`src/ralphd/engine/loop.py`, carrying
`resumed: true|false`), so `events.jsonl` — which is append-only across
resumes — never ends on the previous episode's terminal marker. Without that
event, every follower replaying the log from id 0 would decide a resumed job
had already finished.

### 10.3 Watching a job

Two commands follow a live run, and they read different streams.

`ralphctl watch <id>` follows the **event stream** (`GET /events?since=0`) —
the run's lifecycle: state transitions, iteration boundaries, steering
consumed, budget changes, faults. Human output is one line per event,
`[<ts>] <type> <json-detail>`, with `id`/`ts`/`type` lifted out of the detail
object; `--json` makes it one compact JSON object per line, the shape a
supervising script wants. It reconnects while the container starts (up to 30
attempts, backing off) and dies with exit `4` and
`could not connect to event stream` if it never gets one.

`ralphctl logs <id>` follows the **agent transcript** — what the model actually
said and did. Pretty rendering is the default, produced by
`src/ralphd/cli/log_render.py`:

- boundary headers,
  `── iteration N · phase=… · model=… · approach=… · started <local time> ──`,
  closed once the iteration ends by
  `iteration N done, at …, took …, exit=…, tokens=…, cost=…`;
- assistant text as it streams;
- one compact line per tool call, `→ <tool> <salient argument> ✓ ok
  (<excerpt>)`. The salient argument is `bash`'s command with newlines
  collapsed, `read`/`write`/`edit`'s path, `grep`/`glob`/`find`'s pattern, or
  else the first scalar argument, truncated generously (~300 chars) so nine
  `bash` calls do not render as nine identical lines. Failures get a longer
  excerpt (~120 chars) than successes (~60): the detail matters more when
  something broke;
- one `[thinking…]` marker per thinking block, however many deltas it took;
- `! [malformed log line, N bytes]` for a line that will not parse, rather
  than a silent drop; unrecognized event types are skipped.

| aspect | `watch` | `logs` |
|--------|---------|--------|
| source | `GET /events` (SSE) | `GET /logs` / `GET /iterations/{n}/output` |
| content | lifecycle events | agent transcript |
| tail | not applicable (replays from id 0) | `--tail N`, `-N`, default 50 |
| follow | always | `--follow`, `-f`, `logsf` |
| machine mode | `--json` (one object per line) | `--raw` (NDJSON passthrough) |
| unreachable run | exit `4` after retries | on-disk snapshot, exit `0` |

**`-N` means N rendered lines in pretty mode and N raw events in `--raw` mode,**
and the trim is owned by a different layer in each. `--raw` is a wire contract:
the engine trims, one raw event is one line. In pretty mode a raw `tail=N`
would be the wrong input, because the renderer collapses whole bursts of delta
events into one visible line — so `ralphctl` fetches the *full* untailed
transcript, renders every line, then keeps the last N. `logs <id> -100` always
means "the last 100 lines you would actually see"; boundary lines count toward
N like any other. `-Nf` shows exactly N rendered backlog lines and then
continues from a fresh `follow=true` connection, skipping the raw lines the
backlog fetch already consumed so nothing is double-rendered or dropped. That
connection asks for an explicitly huge tail rather than omitting the parameter,
because `GET /logs` and `GET /iterations/{n}/output` have opposite defaults for
a bare follow — the latter seeks to EOF and replays nothing, which would break
the skip accounting.

**Absolute timestamps come from one shared formatter.** Every human-facing
absolute time ralphd prints — boundary lines, `ralphctl status`, `runs`'
`STARTED` column, the hub — is rendered by
`ralphd.engine.state.format_local_time`, in the host's timezone with the UTC
offset always included so a pasted timestamp stays unambiguous. A relative
duration alone cannot be lined up against anything outside the run — an
upstream outage window, a host reboot, another run's log — which is why the
absolute form is printed alongside (never instead of) `took`. Machine surfaces
keep the raw ISO value, and the hub is handed the formatted string rather than
reimplementing the format in JavaScript.

**A dead container does not cost you the transcript.** The transcript lives in
the run dir (`iterations/NNNN/output.jsonl`), so when a run's API does not
answer, all modes fall back to the same on-disk merge (`ralphd.log_merge`)
that the engine serves from the inside, exit `0`, and print one notice on
**stderr**:

```
ralphctl: on-disk snapshot: the run's API is not reachable, showing the transcript recorded in the run dir
```

stderr, not stdout, so `--raw` keeps its byte-for-byte wire contract and a pipe
into `jq` or `tee` behaves identically for a live and a dead run. A `--follow`
against an unreachable run prints that snapshot and returns cleanly with
`… (nothing to follow)` appended, instead of hanging on a container that will
never answer. `--iteration n` reads from disk the same way. A run id with no
run dir at all is still exit `3`.

A run whose `iterations/` dir is empty — it just started, or died before its
first iteration was recorded — prints the explicit line `(no transcript yet)`
and exits `0`, because zero bytes of output is indistinguishable from a broken
command. The wording is one constant (`ralphd.log_merge.NO_TRANSCRIPT`) so the
hub's log tail says the same thing. `--raw` is excluded on purpose: an empty
transcript honestly is zero events.

**A historical terminal marker never ends a live follow.** Because
`events.jsonl` is append-only across resumes and followers replay it from id 0,
the first terminal `state` event a follower sees may belong to an earlier
episode. `watch` closes on such a marker only when both conditions hold: no
later `state` event in the log supersedes it, and the run's live `/status` does
not report a non-terminal state. Only later *state* events count as
superseding, since the engine emits `on_complete_cmd` log events strictly after
the terminal state and those must not hold the stream open past a real
completion. An idling finished run — API up, state terminal — still ends the
stream, so the rule never turns a completed job into a hang.

While `logs --follow` runs on a TTY, `ralphctl` owns the terminal explicitly.
`_TerminalModeGuard` saves termios state and enters cbreak mode once, in the
main thread, around the entire follow, and restores it on every exit path —
normal return, `KeyboardInterrupt`, `SystemExit`, an arbitrary exception — with
an `atexit` hook as a last resort and an idempotent `restore()` so both firing
is harmless. SIGTERM becomes `SystemExit` for the guard's lifetime so a plain
`kill` unwinds through the same `with` block instead of terminating the process
with no Python-level cleanup. Terminal state belongs to the terminal, not to a
thread, so it is owned by the one code path guaranteed to run to completion.
A daemon thread watches stdin for a single `q` keypress and closes the response
to end the follow cleanly; it is never started when stdin is not a TTY, so a
piped follow never touches stdin.

### 10.4 Steering and control

| command | effect | when |
|---------|--------|------|
| `steer <id> <msg>` | queue guidance, consumed at the next iteration boundary | redirecting the work |
| `steer <id> --now` | queue it and SIGINT the current iteration | stopping active harm |
| `steer <id> --list` | show what has been queued and what the loop has applied | before steering again |
| `amend <id> <task> <text>` | record an operator ruling review must honour (waiver/replacement of a task's criteria) | a PRD requirement is impossible, or a scope call only you can make |
| `amend <id> --list` | show what rulings have been recorded | before ruling again |
| `amend <id> <task> --reopen --file <f>` | reopen a `failed` or `petitioned` task: the file is its replacement criteria, attempts reset, back to `pending`; a `dead_end` or `petition_hold` park that names the task is released by the reopen with no separate `answer` (v0.42 B.3) | a repaired plan or a scope call lets a dead task run again |
| `rule <id> --file <f>` | record an operator ruling; it reaches both judges and planning and releases nothing | you want a call on record, parked or not |
| `answer <id> --secret-handled` | answer the `secret` question a commit-scan hit parked; refused while the commit scan of the offending range still hits, and once clean the run continues at the worker | you removed the secret from the history |
| `resume <id> --rate-limit-wait +N` | resume a run that ended `failed` at the rate-limit ceiling with a raised ceiling (seconds, job.yaml `rate_limit_max_wait_s`) | the window has not reset and you accept more waiting |
| `answer <id> [--waive F1...] [--accept F2...] [--cure-rounds K] [--approaches +N] [--note-file <f>]` | answer the findings question an `awaiting_input` run is parked on | the run asks, and you decide |
| `answer <id> [--note-file <f>]` | release a `petition_hold`, `dead_end` or `verified_unchanged` park once the plan or the state was changed (`amend --waive`, `--status` or `--reopen`, a repair, a commit); any findings option is refused with the park held | the change is made and the run should re-read the plan |
| `interrupt <id>` | SIGINT the current iteration, no guidance | the agent is stuck in one long call |
| `pause <id> [--note <text>]` | hold the loop at the next iteration boundary; `status.json` records `state: paused`, `pausedBy: operator` and the note | you need to look before it continues |
| `unpause <id>` | release an operator pause; refused on an `awaiting_input` run (it is answered: `answer <id>`) and on an `exhausted` run (`resume <id> --<budget> +N`) | after looking |
| `retry <id>` | wake a pending infra backoff wait now | you know the endpoint is back |
| `undefer <id> <task>` | release a deferred task now | the gate it was waiting on has opened |
| `budget <id> +N\|N` | change the iteration budget in flight | it is nearly there and nearly out |
| `abort <id>` | terminate the job, state `aborted`; one abort also ends an `awaiting_input` park or a `paused` hold with no answer and no further dispatch, and `resume` stays available (v0.42 B.4) | the job is wrong, not just stuck |
| `stop <id>` | shut down and remove an idle finished container | reclaiming resources |

**Three things that look similar are not.** `pause` stops the loop between
iterations and changes nothing else — the run stays non-terminal and resumes
exactly where it was. `interrupt` (and `steer --now`) cancels the work
*inside* the current iteration; the loop continues to the next one. `abort`
and `stop` end the job: the run reaches a terminal state and no further
iteration runs. Reach for `pause` when you want to think, `interrupt` when the
agent is doing something actively wrong, and `abort` when the job itself is
the mistake.

**`answer` leaves `awaiting_input`.** The run asks about findings in exactly one
way (§4.1): `state: "awaiting_input"` with the question in `inputQuestion`
(`status.json`, `ralphctl status`, the hub's panel, §11.3). `answer <id>` posts
`POST /answer` through the same `api()` path as `steer`; the hub panel's
`POST /api/runs/<id>/answer` proxies to that same engine route, and all three
reach the one writer `LoopSupervisor.answer` (`engine/answer.py` names the
outcome). `--waive <fid>...` writes each named finding to the waiver store
(`<run_root>/waivers/NNN.json`: the finding's `clause`, its text, the judge, a
timestamp and the note) -- bound to the PRD clause, so it survives every replan
and reaches the review, verdict-gate and planning prompts as an authoritative
"Operator waivers" section; a finding named in neither `--waive` nor `--accept`
is accepted. `--cure-rounds K` (default 1; `0` when only `--approaches` is
given) is the choice: every blocking finding waived passes the verdict, except
that a final review's answer waiving every finding is refused (`409`, the park
left held) while a petition the review was put still has no ruling (§4.3); `K >= 1`
adds K cure rounds to the current approach and cures the accepted findings now;
`0` archives the approach and replans the next one over the current tree.
`--approaches +N` with `--cure-rounds 0` grants N approaches first, for a run
with none left. `--note-file <f>` is recorded as a ruling (`write_ruling`) that
reaches both judges and planning, at every kind of park (the findings parks and the
four that carry no findings: `secret`, `petition_hold`, `dead_end`,
`verified_unchanged`); the output names the file (`rulingFile`) and a note that cannot
be recorded is refused with the park held, never dropped (v0.42 B.5). Exit `0` once the engine accepts the answer;
`5` with the engine's message on a `409` -- the run is not `awaiting_input`,
`K = 0` with no approach left (the message names `--cure-rounds K>=1` and
`--approaches +N`), or `K >= 1` with an accepted `curable: false` finding
(waive it, or take `K = 0`) -- and `1` on a `422` (an unknown finding id, an id
named in both lists, a malformed count). A refused answer changes nothing.
`rule` records a ruling at any time; it no longer releases a park by itself, and
`unpause` on an `awaiting_input` run is refused with `409` naming `ralphctl
answer`.

`undefer` posts `POST /tasks/<task>/undefer` through the same `api()` path as
`steer` and writes nothing host-side; the loop thread clears the task's
`deferredUntil` at its next selection boundary. Exit `0` accepted, `5` with the
server's message on a `409` (job finished, or the task is not deferred), `4`
when the API is unreachable, `3` for an unknown run; an unknown task id is the
engine's `404` and exits `1`.

`steer` takes its message from a positional argument, `--file <f>`, or stdin.
The on-disk filename is always `NNN-<slug>.md` with an engine-assigned
monotonic `NNN` the caller never supplies; a `--name` that already carries its
own `NNN-` prefix has it stripped first, so a slug copy-pasted from an earlier
steering file does not yield `022-019-steering.md`. Steering is cheap and safe
because it applies at a boundary; `--now` is the sharp version, for stopping
harm rather than reprioritizing.

**Steering is not write-only.** `steer <id> --list` prints the same history the
hub's run-detail steering panel shows — sequence, `pending`/`applied` state,
arrival time, `--name`, and a one-line preview of each message, with `--json`
carrying every body in full. It asks the live engine first, because the engine is
the process that decides when an entry becomes `applied`, and falls back to
reading the run dir's `steering/` directory when the container is gone (one
notice on stderr, the same wording `logs` and `tasks` use). `--list` is a read:
it never touches stdin, and combining it with a message, `--file`, `--name` or
`--now` is a usage error rather than a send.

**`amend` is a different kind of write than everything else in this table.**
Every other control verb writes through the engine's HTTP API; `amend` writes
its record from the host process, directly into `config_root(run_id)` (the
directory `start`/`resume` bind-mount `:ro` as `/config`), the exact same path
`job.yaml`/`prd.md` already occupy. That is deliberate: review re-derives its
verdict from the PRD every pass and is outside `STEERING_ACTIONABLE_PHASES`
(§4.6), so a steering message never reaches it — if a criterion turns out to
be impossible mid-run, or the operator wants to make a scope call, `amend` is
the one channel that can still change the verdict, and it has to be one the
run itself cannot forge (§13.4). Storage is `config_root(run_id)/amendments/
NNN-<task-id>.md`, `NNN` assigned by `ralphctl amend` itself; `--list` has no
live half at all (there is nothing an engine could say that disagrees with
the file on disk) and always reads that directory directly. The engine API is
consulted only around that write, never in place of it: `--status` and
`--reopen` ask `GET /tasks/<task>/status-ruling` for the task's authoritative
status when the host cannot read the task record (a live run holds it), and
`--reopen` then posts `POST /reopen` so a parked run applies the ruling at
once -- a reopen releases a `dead_end` or `petition_hold` park that names its task without a separate `answer` (a park that does not name it stays parked). An engine that cannot be reached
leaves the ruling recorded; it is applied at the next step boundary or start.

`retry` targets a **degraded** run — `health: degraded` with a populated
`infraWait`, sitting out an LLM-endpoint outage on an escalating backoff. It
posts `POST /retry`, cutting the current wait short and attempting the phase
again immediately, and resets the outage-budget episode clock so the wait
accumulated so far stops counting against `infra_outage_budget_s`. The attempt
number keeps escalating, so the *next* automatic backoff is unchanged. It never
unpauses a paused run and never touches steering. Exit `5` when the run is not
in an infra wait.

`budget` changes a running job's iteration budget through
`PATCH /config/budget` without restarting the container — the answer to "the
job is nearly there and nearly out of iterations". `+10` is relative, a bare
`40` absolute; a bare `-5` is an *absolute* -5 and is rejected rather than read
as a decrement, so lowering a budget means passing the value you want. The new
value takes effect at the next boundary and every accepted change emits a
`budget_changed` audit event. It is a live-engine change to `/config/job.yaml`
(read-only, the engine never rewrites it) that still persists across a
resume — a fresh container's own startup seeds its budget from the larger of
status.json's and job.yaml's figures (task 010, #51) — so `resume <id>
--iterations +N` (task 011) is only needed to add *more* on top, adding to
that same effective number rather than to job.yaml's alone. Exit `5` when the
engine refuses (the result would fall below `iterationsUsed`, or the job is
finished), `2` for a malformed spec. `--cure-passes` raises the same knob a fifth way: the CURRENT
approach's cure-round allowance, which review's own channel and the peer
verdict gate's draw on together (per approach, v0.36 requirement C.2),
engine-applied via `LoopSupervisor.set_cure_pass_ceiling` and recorded under
`cureRoundTopUps` for that approach only, refused with `5` when the result
would fall below the rounds the approach has already spent. Like
`iterations`, and unlike `--approaches`/`--timeout`/`--iteration-timeout`
(#94 (c)+(d)), `--cure-passes` PERSISTS across a plain resume (it is
disk-backed) — so a run parked on spent cure rounds
(the peer gate's park) over an all-curable rejection can have its
allowance raised and then be answered into taking the cure pass it was parked
over, with no container restart required; a mixed or all-incurable rejection
parked on the same spent rounds cannot be cured by any allowance (`answer`
refuses `K >= 1` for an accepted `curable: false` finding). `--rate-limit-wait`
sets the ceiling, in seconds, on the run's total rate-limit waiting
(`rateLimitMaxWaitS`, §8.4) and persists across a plain resume the same way; a run
that ended `failed` at the rate-limit ceiling is not live, so `budget`
cannot reach it: `ralphctl resume <run> --rate-limit-wait +N` raises job.yaml's
`rate_limit_max_wait_s` and resumes it, and the resumed engine process starts
the count from zero. `--input-timeout N|+N`
sets the input timeout in minutes (`0` = never, §4.5); it is applied live
(moving the expiry of a run already `awaiting_input`) and written to the run's
job.yaml (`input_timeout_min`) by the CLI, so it persists across a resume.
`--spend HAT=+USD|USD|none` and `--spend-approach HAT=+USD|USD|none` (v0.39, #321;
repeatable, combinable with every lever above) top up (`+USD`), set (`USD`) or
remove (`0` or `none`) the overall and the per-approach spend cap of a hat, of
`total` or (v0.40, #325) of a provider (`--spend <PROVIDER>=+USD`): a set or
top-up overrides an entry from the registry, a template or a `start` flag and
records source `budget`, `0` or `none` removes the entry from that level
entirely, and a provider no lineup model is on is refused (exit `2`, `422`
live) listing the providers in use, each with the hats whose models run on it,
as is one with an unpriceable model on it (the provider, each hat and model
named). Each changed cap prints one line; a provider cap's line reads
`spend cap <provider> (provider): $<old> (<source>) -> $<new> (budget)` (`none`
for a side with no entry), naming the layer it overrides, while a hat's line is
0.39's `spend cap <hat>: $<old> -> $<new>`: `PATCH /config/budget` carries `spendCaps` (`{"overall": ["review=+5"],
"per_approach": [...]}`), the engine rebinds its caps at the next boundary (a
running iteration keeps the caps it was dispatched with) and the CLI writes the
result to the run's job.yaml `spend_caps` with source `budget`, so a `resume`
keeps it; a run with no live container is changed in job.yaml alone. A top-up of
a cap the run does not have, a malformed spec or a non-positive amount exits `2`
with nothing changed, and a cap set or topped up on a hat with no price in the
pricing chain is refused as `start` refuses it (exit `2`, §6.2). A run
`exhausted` by spend, a provider cap (`spend:<provider>`) included, is resumed by
a plain `resume` once the top-up lifts every spent cap above its spend; until then
`resume` exits `2` naming each cap still spent with its spend (§4.5), a provider
cap as `the <provider> provider`.

`abort` terminates the job, honouring the run's on-complete mode. `stop` shuts
down an idle *finished* container — `/shutdown`, then `docker rm -f`, then
reaping the run's siblings — and refuses a still-running job with exit `5`
(abort first, or `--force` to abort and stop in one step); it never deletes the
run dir. **Neither can be undone by self-recovery:** both record the operator's
intent as `operator-termination.json`, which is what stops
`ralphctl doctor --fix` from resurrecting the run later. `stop --force` is the
case that marker exists for, since it removes the container while `status.json`
may still say `running`, which on disk is otherwise indistinguishable from a
crash.

`rm` deletes a run's registry dir — history, artifacts, and the workspace if it
was internal — plus its persisted config dir. It requires the container to be
gone (exit `5` otherwise) and asks for confirmation on a TTY unless `--yes` is
given; declining exits `1`.

`rm --force` makes disposing of a finished run **one** command instead of `stop`
then `rm`: it runs exactly `stop`'s teardown first (`/shutdown`, `docker rm -f`
the job container, reap the run's siblings, record the operator-termination
marker) and then deletes both directories. It is a shortcut past a *stale*
container, not a way to kill live work — it deletes only when the run's recorded
state is terminal (or `finishing`/`exhausted`, neither of which has an iteration
in flight, and then only once their container is no longer running), and
anything else (`starting`/`running`, an unrecognized state, a non-terminal run
whose container still runs) exits `5` having touched nothing at all: no
container removed, no directory deleted. A terminal run whose container is
kept up on purpose (`on_complete: idle`) is still stopped and removed. Killing a live job stays explicit (`abort`, or `stop
--force`). A run whose container docker reports absent takes the plain path, so a
zombie run dir still recording `running` remains deletable as before.

The CLI reads the job container in four states through one strict liveness
reading: **absent** needs docker's explicit missing-container response for that
container name as the whole of its error output (a refusal that merely quotes
the phrase is not one), and an unreachable daemon, a malformed answer (output
that is not valid UTF-8 included) or any other inspect error is
**unknown**; the other two are **exited** and **running**. A run dir with no
`status.json` is an engine that died at startup: with an exited container
`ralphctl status` reports `startup_failed` with the exit code and the last 50
log lines (docker is asked for the whole log, never `--tail`, with its line ends as
docker returned them, and its two streams are scrubbed with the run's secret map,
line ends normalised to LF on each joined text, so a CR ending one stream and an LF
opening the other are one line break of the join that puts them together (stdout
then stderr, or stderr then stdout), each stream apart and the two joined every
supported way (with and without a line break between, in either order), and what
each reading masks is carried back as source spans of the original stdout and stderr
text, as the redactor itself reports them while it masks (exact offsets, including for
escaped spellings; never inferred from the masked text), one span per masked value, and one
per occurrence of a registered value the masking cut into when two values overlap or one
repeats over itself, so every character of every value is in a span (never the kept text between two masks, such as a
checkpoint line run on into the other stream's credential, nor text a match completes only with the characters of an
earlier replacement's marker, which stands for that marker's spans alone), united across readings (every reading is projected, also two whose text is
the same at different source locations, as when stdout and stderr are identical): a line is hidden when any span touches it and shown
whole otherwise (a neighbouring line is never hidden for sharing a reading's line
with a credential), before any edge is trimmed, the
log is split or the last 50 lines are selected, so a
multiline secret is masked across its line breaks, also when it runs from the end
of stdout into stderr; recorded once in the run dir as
`startup-failure.json` and reused), and `rm --force` removes the container and
then the run; with an absent container `status` reports `startup_failed` with no
log and `rm --force` removes the run. `rm` and the hub's delete endpoint refuse a
running or unknown container, a `status.json` that exists but is unreadable, not
UTF-8 or malformed, and a container docker will not remove (the run is kept).

Known limitation of the startup tail: the neighbour-preservation claims above are best effort, and the tail may mask an untouched line next to a credential (for instance a stdout without a final line break, repeated retained text or a re-encoded escaped spelling), which fails safe because no credential fragment is ever shown.

`repair <id>` sits one step outside the control set: it does not talk to a
running engine but validates a run dir left inconsistent by a crash, reporting
every issue it finds — malformed JSON, missing fields, unrecognized `state` or
task `status` values, a `schemaVersion` newer than this build knows, duplicate
task ids, and the dangling-container condition — without guessing at a fix. Two
guarded flags do write: `--set-state <state>` overwrites `status.json`'s
`state`, adding a `reason` naming the container and its fate (vanished, or
present but exited) when the run really
was a zombie; `--env KEY=VAL` (repeatable) updates `env-wiring.json` in place,
preserving key order and mode `0600` and recording only the key name — never
the value, in stdout, stderr, or the `type: repair` audit line every invocation
appends to `events.jsonl`. Like `resume`, it refuses a live container (exit
`5`), because a live engine owns that run dir's state. Its dangling-container
check, and the remedy text it prints, are one implementation shared with
`doctor`'s `danglingRegistryEntries` report and `status`' own warning, so the
three surfaces can never disagree about whether a run is a zombie or recommend
different next commands.

### 10.5 Inspecting a finished job

`ralphctl status <id>` is the one-screen answer. It prefers the live API and
falls back to the run dir when the container is gone, reconstructing the fields
the engine would have computed (`health`, `infraWait`, `reflect`, and the
`tasks` counts via the shared `task_counts`) so both presentations carry the
same information. Human output is a block of aligned labels:

```
run:       v05-smoke
state:     running  (live api: True)
verdict:   unverified
duration:  1h 12m  (elapsed)
started:   2026-08-19 09:14:02 +0300
wall:      1h 12m
active:    1h 12m
phase:     review  approach 2/3
iteration: 5/8
model:     amazon-bedrock/eu.anthropic.claude-opus-5  (gateway id: eu.anthropic.claude-opus-5)
image:     ralphd:9f2c1a4b7d80  (id 0f1e2d3c4b5a)
tasks:     5/7 completed (1 in-progress, 1 pending)
usage:     $0.56, 625k tokens (planning $0.10 / worker $0.40 / review $0.06)
```

The timing lines come from one shared helper, `run_timing` in
`engine/state.py`, which the hub's run header calls too. `started:` is the
run's **original** start: `firstStartedAt`, else the `ts` of the first line of
`events.jsonl` (read as a single line, never the whole file), else the
earliest episode start on record (`previousEndings[].startedAt`, `startedAt`). `resumed:` is the
current episode's `startedAt` and is printed only when the run has more than
one episode. `wall:` is the original start to `endedAt` (to now while the run
is live, to the last status write for a vanished container). `active:` is the
sum of every episode's own wall clock (each `previousEndings[]` entry's
`startedAt` to `endedAt`, plus the current episode) minus `pausedTotalS`, and
the line is omitted when any episode's start is unknown. `ralphctl runs` keeps
its columns.

Three of those lines answer "which run am I actually looking at", and each is
printed only when the run state carries it. `phase:` carries the **approach
counter against its limit** — `approach 2/3` when the run's `maxApproaches` is
recorded, a bare `approach 2` when it is not (a pre-v0.6 run dir, where the
denominator is unknown and is never guessed from this host's config), and no
approach segment at all for a run that has not entered the review ladder.
`model:` names the id `pi`
**resolved**, as observed in its own message stream, not the ref the operator
asked for — which is `null` exactly when nothing was pinned — with the
`(gateway id: …)` suffix only when the provider's own id differs. `image:` names
the job image the container actually got, reference plus the daemon's short id.
The `model:` and `image:` lines are omitted rather than printed as `None`, and
`--json` carries the raw
fields (`approach`/`maxApproaches`, `model`/`modelRaw`,
`image`/`imageId`/`imageSource`/`imageHash`/`imageBase`/`imageDockerfile`),
explicitly `null` when unknown.

Additional lines appear only when they have something to say, which keeps a
healthy run's output short:

- `reason:` — the terminal state's explanation, wrapped across lines.
- `deadline:` (task 007, #72) — shown only when `status.json` carries the
  `deadlineBeatVerdict` marker (task 006, above): every task was completed,
  the worker's own `COMPLETE` was already honoured, and the deadline took
  the last review attempt before it could ever render a verdict. `state`/
  `verdict` above still read the ordinary `failed`/`unverified` — that ruling
  stays the review hat's alone to grant — so without this line the run reads
  on screen exactly like an ordinary failure; it names both timestamps the
  marker carries and says outright that the ending is not a judgement on
  the work. `--json` carries `deadlineBeatVerdict` itself through untouched.
- `degraded:` — the run is sitting out an infra outage: attempt number, phase,
  a ticking countdown to `nextAttemptAt`, the episode's wait against the outage
  budget, and the underlying `error`. A degraded run *between* two waits (the
  retry attempt itself is running, `infraWait` back to `null`) says so
  explicitly. A run that merely looks stuck at `state: running` is the failure
  mode this line exists to eliminate.
- `container:` — in bold red, the zombie warning: no container is running for
  this run — it either appears gone or is present but exited (issue #31) —
  while `status.json` still records a non-terminal state, so this run stopped
  without recording a terminal state; diagnose with `ralphctl repair <id>`.
  Said once, explicitly, rather than leaving the operator to join
  `state: running` and an unreachable-API note printed lines apart.
- `reflection:` — `failed (<error>)` when a post-terminal reflect iteration
  failed. It needs its own line precisely because that failure deliberately
  leaves `state`, `verdict` and `reason` untouched: otherwise the only trace is
  a file in the artifacts tree, and the run looks like reflect was never on.
- `auto-resume:` — the crash-loop guard gave up after N attempts. A run
  self-recovery has stopped retrying is otherwise invisible: it sits recorded
  `running` with no container and nothing ever happens again.
- `!! UNCONSUMED STEERING:` — in bold, guidance queued but not yet picked up.

`ralphctl tasks <id>` prints one line per task, `[<status>] <id> <title>`,
asking the live `GET /tasks` first and reading the run dir's `tasks.json` when
the container is gone. Neither path ever answers "no tasks" for a plan it merely
failed to parse: the engine replaces the record and the run dir's view
atomically (§5.1.1), but a view can still fail to parse (a run dir from before
the engine owned the plan, a hand edit, a damaged disk), so such a read is
re-read briefly and then served from the last version that *did* parse, marked
stale on stderr (§5.3). With `--json` it is the raw
payload, carrying each task's `successCriteria`, `dependsOn`, `priority` and
`validationNotes`, plus the `tasksStale`/`tasksSource` flags that say which read
answered.

**Four commands answer the questions `status` deliberately does not.** Each reads
the run dir alone (§10.1) and takes `--json`:

| command | the question |
|---------|--------------|
| `iteration <id> <n>` | what happened to iteration `n`: phase, start/end, duration, why it ended, its own tokens and cost, and its full transcript (`--no-log` for the header alone) |
| `fault <id>` | why the run is in trouble: the fault's class, the signature its error text matched, the retry ladder so far, what is left of the outage budget |
| `cost <id>` | what it spent, per phase and per approach, with quoted, derived and unavailable money each labelled as such (§8.6) |
| `docs <id> [name]` | the prose the run left behind — `notes.md`, `review-findings.md`, `composite-prd.md`, `debt.md` — and the effective `job.yaml` with secret values redacted |

Each document's operator-facing key (`state.run_document_keys()`, in listing
order) is `notes`, `findings`, `composite-prd`, `debt`, `job`, `run-record` or
`run-record-json`; either the key or the file name works for
`docs <id> <name>`. `debt` is the debt ledger's own key (task 006, requirement
A.3, #155) — `debt.json` rendered for a human at `debt.md` — and it appears in
the no-name LISTING (`state.run_documents()`) exactly like every other
document: with its size when the run wrote one, or `state.RUN_DOCUMENT_ABSENT`
when it never did.

A missing iteration exits `1` naming the ones that do exist, an unknown document
name exits `2` listing the keys, and an unknown run is exit `3` as everywhere
else. Each of the four renders the same text its hub dialog shows (§11.3), from
one shared shaping in `engine/state.py`, so the terminal and the browser cannot
grow two vocabularies for the same file.

`ralphctl artifacts <id> ls|pull [dest]` reads `<run-dir>/artifacts` **directly
off disk**, so it works for a dead container, a finished run, and a run whose
image no longer exists. `ls` prints `size  path` per file, or `(no artifacts)`;
`pull` copies the tree to `./artifacts` unless another destination is given.

Where the job's own output lands, all of it under `~/.ralphd/runs/<id>/`:

| output | location |
|--------|----------|
| artifacts the agent produced | `artifacts/` |
| review findings | `review-findings.md` |
| agent working notes | `notes.md` |
| per-approach archive of the three above | `approaches/<NN>/` |
| reflection report | `artifacts/reflection/report.md` |
| failed reflection | `artifacts/reflection/FAILED.md` |
| per-iteration metadata | `iterations/<n>/meta.json` |
| per-iteration transcript | `iterations/<n>/output.jsonl` |

**`verdict: "verified"` is the only success signal.** A `state: succeeded`
without it cannot occur, and a `failed` run still leaves useful state — read
`review-findings.md` and `notes.md` before resuming or starting a new job.

### 10.6 Machine-readable output

`--json` is a global flag and a stable interface, not a debugging convenience:
it is what an external orchestrator drives ralphd through, and it is
deliberately sufficient to run a job end to end without ever parsing human
output. It is honoured by `start`, `runs`, `status`, `tasks`, `watch`,
`resume`, `steer` (including `--list`), `interrupt`, `pause`, `unpause`,
`retry`, `budget`, `abort`, `stop`, `rm`, `repair`, `iteration`, `fault`,
`cost`, `docs`, `artifacts`, `doctor`, `config`, and the `ls`-style actions of
`skills`, `creds`, `prompts` and `llm`. `logs` uses `--raw`
instead, since its machine form is the engine's own NDJSON.

The shape follows two rules. Proxying commands print the engine's response
verbatim — `budget` emits
`{"iterations": 40, "previous": 25, "iterationsUsed": 17}`, `retry` emits
`{"retrying": true}` — so the CLI never becomes a second schema to keep in
sync. Commands that compute something add fields rather than replacing them:
`status --json` carries `live`, `containerGone`, `dangling`,
`containerLiveness`, `autoResume`,
`durationSeconds`, `sinceLastUpdateSeconds` and
`currentIteration.elapsedSeconds` beside the engine's own fields, and every
absolute-time field keeps its raw ISO value while human renderings live in
separate `*Local` keys.

For a supervising script, `watch --json` is the completion primitive:

```console
$ ralphctl --json watch <id> | jq -c 'select(.type=="state")'
```

It exits at the run's real terminus, including on a resumed run whose log
still carries an earlier episode's terminal event (§10.3).

`ralphctl runs` sorts with `--sort {approach,cost,iterationsUsed,phase,runId,
startedAt,state,tasks,verdict}` and `--reverse`, defaulting to `startedAt`
descending — newest first, not the alphabetical order a directory listing
yields. Keys sort on raw payload values, not rendered cell text:
`iterationsUsed` numerically rather than on the `"17/250"` string, `approach`
on the bare counter rather than on the rendered `10/12`, `tasks` on the
**completion ratio** so `5/7` outranks `100/250`, `cost` on the raw
`costUSD` number rather than the rendered `$0.5600`/`unavailable` string,
`startedAt` on the parsed instant so ISO values with different UTC offsets order correctly,
and `state`/`verdict` in lifecycle order (`starting → running → paused →
finishing → succeeded → failed → aborted`, and
no-verdict → `unverified` → `verified`). Missing values
sort last, and the run id breaks ties so the order is total and stable.
`startedAt`, `iterationsUsed` and `approach` start descending; `--reverse`
flips whichever direction the key starts with. A run with no plan at all has no
ratio rather than a zero one, so it sorts last ascending instead of pretending to
be 0% done — the same "unknown is not zero" rule that keeps its TASKS cell blank
instead of `0/0`. `cost` likewise starts ascending, and a run whose cost is
unknown (no `usage` in `status.json`, or nothing priced) has no number rather
than `$0`, so it sorts last ascending. The COST column of the table prints the
`costDisplay` string, the very total the run detail header shows, from
`status.json` alone.

**Those nine keys are exactly the hub's nine sortable columns, and both
surfaces use one implementation** (`sort_run_rows`/`RUN_SORT_KEYS` in
`main.py`, mirrored by `RUN_COLUMNS` in `app.js` against the same raw fields).
`--json` emits the human table's rows in the same sequence, so a script and a
reader never disagree about which run is first, and it carries the raw counts
(`approach`/`maxApproaches`, `tasksCompleted`/`tasksTotal` and the
validation-failed / in-progress flags) beside the rendered cells.

### 10.7 Exit codes

| code | meaning | examples |
|------|---------|----------|
| `0` | success | including a fallback that served on-disk data |
| `1` | generic error | `docker run` failed; malformed `status.json`; a `doctor`/`repair` run that found issues; `--no-detach` finishing with neither the API nor a readable `status.json` in the run dir reporting a verdict; a declined `rm` confirmation; an `iteration <n>` or `docs <name>` that was never written |
| `2` | usage error | argparse rejection; missing `--prd`; a run id that already exists; a `--workspace`/`--creds`/`--skills` path that is not a directory; an unnamed second `--workspace`; a malformed `--iterations`/`budget` spec; an invalid `--set-state` value or `--env KEY=VAL`; an invalid `prompts set` phase; a `creds add` file that is neither `.env` nor `.vars`, or a `--kind` that contradicts it; a `skills add` dir with no `SKILL.md`; an unknown `config` key or invalid value; an unknown `docs` name; `steer --list` combined with a message to send; two of `--image`/`--base-image`/`--dockerfile` set at one level; a `--dockerfile` path that is not a file with a `FROM` |
| `3` | run or profile not found | no such run dir; an unknown `--template`; an unknown LLM profile name |
| `4` | container or API unreachable | `API unreachable: …`; no `apiUrl` recorded; `could not connect to event stream` |
| `5` | operation invalid in the current job state | HTTP `409` from the engine; `resume`/`repair` against a running container; `stop` on a live job without `--force`; `rm` while the container exists; `rm --force` on a run whose recorded state is not terminal, whose container is running or unknown, or whose `status.json` is unreadable; `budget` below `iterationsUsed`; `steer` on a finished job; `retry` on a run that is not waiting; `undefer` on a finished job or a task that is not deferred |
| `130` | a follow was interrupted with Ctrl+C | `logs -f`, `logsf` |

Code `5` is the one worth designing against: the command was well-formed and
the run exists, but the run is in the wrong state for it. An orchestrator can
treat `5` as "re-read `status` and pick a different verb", distinct from `2`
(fix the command) and `4` (retry later).

`130` follows the shell convention that a process terminated by signal N exits
`128+N`, so SIGINT gives 130. `^C` out of a follow is a normal user-requested
stop, not a crash: it is caught explicitly rather than left to Python's default
handler, so it produces no traceback, and `_TerminalModeGuard` has already
restored the terminal by the time the process exits (§10.3). `doctor --fix`
never changes `doctor`'s exit code — it stays the AND of the preflight checks,
because a recovery sweep's outcome is reported in its own fields and must not
turn a healthy host into a failure.

## 11. Hub UI

### 11.1 Serving it

`ralphctl ui [--port N] [--bind ADDR]` starts the local web hub in the
foreground and prints where it is:

```console
$ ralphctl ui
ralphctl: serving hub at http://127.0.0.1:41235 (registry: /home/you/.ralphd)
```

`--port` defaults to a free ephemeral port. Ctrl-C stops it; the socket is
closed on the way out. The server is `src/ralphd/cli/ui_server.py`: a
`ThreadingHTTPServer` on `http.server` and `urllib`, with no `fastapi` or
`uvicorn` on this path even though those are dependencies of the engine side of
the same package. The hub is a host-side convenience and must not drag a web
stack into a `pipx` install.

It is also **not a second source of truth**: every JSON endpoint under `/api/`
either reads `~/.ralphd/runs/*` off disk or proxies the run's live container API
and falls back to disk when that does not answer. No state is written, there is
no database, and a dead run never produces an error — only stale-but-valid data
marked as such.

**`GET /api/runs/<id>` carries an `ETag` (task 003, requirement A.1).** The
server derives it from the run's own on-disk timestamps — the max `mtime`
across `status.json`, `tasks.json`, `events.jsonl` and the newest iteration's
`meta.json` — so it changes exactly when the payload it would compute *would*
change, never more, never less. A request that sends that same tag back as
`If-None-Match` gets a bare `304` with the `ETag` repeated and no body; there
is nothing to recompute or resend, since nothing in the run dir has moved
since the `200` that produced it. Two small in-memory derivation caches (task
004, requirement A.2) save the recomputation on a miss too: an
iteration-row cache keyed per run id and iteration number on `(meta.json
mtime, transcript size)`, and a `tasks.json`-shaping cache and a
`status.json`-shaping cache each keyed on their own file's `mtime`. All three
(`_ITERATION_ROW_CACHE`, `_TASKS_BLOCK_CACHE`, `_STATUS_BLOCK_CACHE` in
`ui_server.py`) live only in the hub process's memory, are dropped for a run
the moment that run is deleted, and never answer for any run but the one they
were keyed on — so this is still not a second source of truth, only a memo of
a computation the same on-disk files would reproduce.

**The client backs off, and pauses while its tab is hidden (task 005,
requirement A.3).** The run-detail poll (§11.3) sends the last `ETag` it saw
back as `If-None-Match` on every tick; two consecutive `304`s, or the run
leaving `state: "running"`, widen that view's own polling interval from the
normal 4 seconds (`REFRESH_MS`) to a fixed 20 seconds (`BACKOFF_POLL_MS` —
inside the PRD's 15-30s band), snapping back to 4 seconds the instant a
poll's payload actually differs again. Every view arms its refresh timer
through one shared `scheduleRefresh()`, which refuses to arm one at all while
`document.hidden`; a single page-level `visibilitychange` listener stops
whichever timer is currently running the moment the tab is hidden and
restarts it, at whatever interval was already in force, the moment the tab is
shown again — so a hub tab left open in the background neither polls nor
advances its own back-off state while nothing is looking at it.

Everything that is not `/api/` is served from the static bundle packaged in the
wheel, `src/ralphd/cli/web/`: `index.html`, `app.js`, `style.css`. Plain
hand-written HTML, JavaScript and CSS — **no npm, no node, no bundler, no
build step**, and no separate frontend server process. `index.html` is 19 lines
and loads one script; the bundle talks only to the JSON endpoints, via
`fetch()`, and re-renders on a 4-second timer. A path that does not match a
real file under `web/` falls back to `index.html`, so a browser refresh on a
run's detail URL still loads the app shell (routing is client-side via
`location.hash`); a path that tries to escape the static root is refused with
`403`; and if the bundle is missing from an installed build, non-`/api` paths
return a plain-text "static hub bundle not installed in this build" rather
than crashing the server.

**The bundle is mount-agnostic.** A reverse proxy may publish the hub under a
path prefix (`tailscale serve --set-path=/ralph`); such a proxy strips the
prefix before proxying and forwards no header naming it, so the server cannot
know it is mounted and does not try. `index.html` references its two assets
relatively, and `app.js` derives `HUB_MOUNT` from
`document.currentScript.src` and prepends it to every request — `""` at the
root, so an unproxied hub issues exactly the requests it always did. The
document URL must end in `/`, since `/ralph` resolves the bundle's own assets
above the mount; `tests/component/hub/test_hub_path_prefix.py` fixes both halves and the
trailing-slash rule, and `tests/e2e/test_hub_path_prefix_browser.py` drives the run list under the mount.

### 11.2 Run list

The default view (`#/`) is a table of every run under the registry, refreshed
every 4 seconds, with the run id linking to its detail view. Its nine columns
are exactly the nine `ralphctl runs --sort` keys:

`RUN` · `STATE` · `VERDICT` · `PHASE` · `APPROACH` · `TASKS` · `ITERATIONS` ·
`STARTED` · `COST`

Every header is click-to-sort; clicking the active column reverses it; the
active column carries a `▲`/`▼` indicator and an `aria-sort` attribute. The
default is `STARTED` descending — newest first. Sort keys are the raw payload
values, not the rendered cell text, so `ITERATIONS` sorts numerically on
`iterationsUsed` rather than on the `"17/250"` string, `TASKS` on the
`tasksCompleted`/`tasksTotal` ratio rather than on `"5/7"` (a run with no plan
has no value and sorts last ascending), `STARTED` on the parsed instant, and
`COST` on the raw `costUSD` (a run with unknown cost has no value and sorts
last ascending), and `STATE`/`VERDICT` in lifecycle order.

**The cells themselves are rendered by the server**, not composed in the
browser: `approachDisplay` (`2/3`, bare `2` when the run recorded no ceiling,
empty when it never reached an approach), `tasksDisplay` with its trouble flags
and stale pill, `costDisplay` (the COST cell: the run detail header's own total
string, empty for a run with no usage). The raw numbers travel beside them for sorting.
The same strings are what `ralphctl runs` prints, from the same formatters in
`engine/state.py`, so a terminal and a browser tab cannot word the same run
differently.

**The chosen sort lives outside the DOM.** `load()` rebuilds the whole table
every 4 seconds, so sort state held in the markup would be destroyed on each
refresh; it is a module-level object in `app.js` instead, read on every rebuild.

A run flagged `containerGone` gets a highlighted row (`tr.row-warning`) and a
`⚠ container gone` marker next to its state pill, so a zombie does not look
like a healthy `running` run in the list either.

The list endpoint reads `status.json` and nothing else per run, plus exactly one
hardened `tasks.json` read per row (§5.3, `persist=False`: a viewer writes
nothing into somebody else's run dir), so listing stays cheap however many dead
runs the registry holds and **makes no live API call at all** while rendering.
Only rows that *could* be zombies — recorded state non-terminal — are probed,
concurrently, with a bare loopback TCP connect on a 0.3s timeout and a thread
pool capped at 8; no `docker` CLI is involved, deliberately, since the hub has to
work where the docker socket is not. A terminal run is unreachable by design and
always reports `containerGone: false`.

### 11.3 Run detail

`#/run/<id>` renders one run from a single payload —
`{runId, live, containerGone, deletable, deleteRefusal, status, tasks,
iterations, parkedQuestion, currentIteration, undeferAvailable}` — where
`status` and `tasks` are proxied from the container when its API answers and read
from disk otherwise, `iterations` is always read from
`iterations/*/meta.json`, and `currentIteration` is the Current iteration
panel's own fields, built from the other three (#288). Every panel below it is one further endpoint, and only
four of them have a live answer to prefer at all: the run payload, the log tail,
the PRD and the steering history proxy the container and fall back to the run dir;
the iteration, document, artifact, fault and cost views are **on-disk only by
design**, because the engine, the agent and `start` write those files into the run
dir themselves and a live proxy would only add a way to disagree.

- **Parked-question card** (task 007, v0.26, #269; v0.36 requirement C.1) — shown
  for every run whose `status.state` is `awaiting_input` and for no other state:
  `parkedQuestion` is `null` for a running run, an operator-`paused` run, an
  `exhausted` hold and every terminal run. It reads the run's persisted
  `inputQuestion` (§5.2), which the payload carries whole under
  `parkedQuestion.inputQuestion` and the card renders as the `question`,
  `trigger`, `judge`, `cure rounds` (used of allowed), `expires` (`never` when
  `expiresAt` is `null`) and `on timeout` rows beside the legacy ones below.
  Read entirely on disk (`state.parked_question`, the same on-disk-first
  discipline `escalation_pause_markers` already uses) off `status.json` plus
  the MOST RECENT matching `operator_escalation` event NOT YET ANSWERED by a
  later resume with no fresher matching escalation since, plus the on-disk
  structured findings sidecar — never a second live-only path; an
  `awaiting_input` run with no such event still yields the card, built from
  `inputQuestion` alone. The commit-secret park
  (`LoopSupervisor._park_for_commit_secret`, §4.6) is an `awaiting_input` run
  whose record is its `commit_secret_scan` event, never an
  `operator_escalation`, so its card is built from its `inputQuestion`
  (`kind: secret`) alone and cannot resurrect an already-answered review
  gate's own question; it is answered with `ralphctl answer <run>
  --secret-handled`. Carries: `reason`,
  `approach`/`maxApproaches`/`approachOfMax` (`"approach n of m"`),
  `parkedAt` (that event's own timestamp), `replanAvailable` (present only
  for review's park), `blockingCount`/`residualCount` (the on-disk
  findings sidecar's own severity split, not merely the event's blocking
  list; each equals the number of `findings` entries of that severity), `findings` (one entry per finding, blocking AND residual, each
  `{id, severity, clause, evidence, cured_when, invalidates}`: first every
  blocking finding in the escalation's own order under the same 1-based
  `F<n>` labelling the escalation text and `ralphctl amend` already share,
  then every residual finding off the on-disk sidecar, in the sidecar's
  order, under its own 1-based `R<n>` labelling so a residual never shifts
  an `F<n>` id; a residual's `cured_when` is `null` when it has none and
  `invalidates` is `[]` when absent),
  and `consequence`: `taskIdsValidatedToPending`, `insertCount`,
  `costSpentThisApproach`, `tokensSpentThisApproach` (the same A.7 preview
  numbers the escalation event already carries) plus `nextStepIfUnanswered`
  (`"cure_pass"` \| `"archive_and_replan"` \| `"finishing"`, cure task
  cure-01-05 adds the third value, §4 above) naming which of the
  three an unanswered pause is about to take. Every finding's `evidence` is
  carried whole, never truncated. An event lacking `approachOfMax` or the
  spend pair still yields them: `approachOfMax` from the event's `approach`
  and `status.maxApproaches`, the spend from `status.usage.byApproach[
  str(approach)]` (a parked run spends nothing while parked). The run-detail `ETag` (§ below)
  already moves whenever `events.jsonl` gains a new entry, so a fresh
  escalation is never served stale under an unchanged tag -- but `app.js`'s
  poll loop (cure-01-01-5, B.3-B.5) never rebuilds the panel over an
  UNRELATED move of that tag: it keeps the last rendered `parkedQuestion`
  as JSON (`lastParkedQuestionJSON`) and only calls `renderParkedPanel`
  again when the freshly-fetched `parkedQuestion` differs from it, so an
  unrelated event (a `notification.failed`, a fresh iteration's `meta.json`
  write, anything that moves the tag without changing which question is
  parked) leaves the operator's own in-progress draft name/ruling text
  exactly as typed. A genuinely different question -- a fresh re-park over
  new findings, or the pause getting answered/resumed (`parkedQuestion`
  turns `null`) -- always differs there and rebuilds: the panel disappears
  for an answered pause, and a re-park gets its own fresh, EMPTY answer box
  rather than the previous, unrelated question's stale draft. Task 008 (v0.26,
  #269) renders this payload: `app.js`'s `renderParkedPanel` builds a
  full-width **parked panel** at the very TOP of the run page (ahead of the
  summary card, and ahead of the Steer/Rule sections further down, which
  stay their own separate sections) whenever `parkedQuestion` is present --
  reason, approach n of m, how long the run has been parked, `replan
  available`, the blocking/residual counts, the consequence of not
  answering (spelled out in prose from `consequence`), and every finding by
  `id`/`severity`/`clause`, each a native `<details>` disclosure expandable
  to its own `evidence`/`cured_when`/`invalidates` -- the evidence block
  scrolls (CSS `max-height`/`overflow`) rather than truncating, matching the
  payload's own "never truncated" promise. `null`/absent `parkedQuestion`
  renders no panel at all. cure-01-01-5 (B.3-B.5, adopted #270 D.14) places
  the findings list in a LEFT column and the answer box plus its two
  actions in a RIGHT column at desktop widths (`.parked-panel-columns`,
  `min-width: 900px` in `style.css`) -- a live browser probe on an earlier
  checkout found both spanning the panel's full width and STACKED, the
  answer strictly below the findings rather than beside them. Narrower than
  that breakpoint the two columns stack vertically in the same order
  (findings, then the answer box, then the two actions) the panel already
  used before this fix. The runs list's own `\u23F8 parked for input`
  marker (task 017, A.7) becomes a link straight to `#/run/<id>` -- landing
  on the parked panel at the top of that page -- on both the runs-list row
  and the run-detail page's own state cell; the escalation-hold and
  undelivered markers stay plain text, since neither answers to a panel of
  its own. No new frontend dependency: the panel is built with the same
  `h()` helper every other view already uses. Task 009 (v0.26, #269) adds
  the panel's own answer controls, directly below the findings list, ahead
  of the Steer/Rule sections further down (which stay exactly as they
  were): a **waive checkbox** on every finding (`parkedFindingItem`'s own
  `#waive-<id>` input) whose ONLY effect is composing one editable line
  (`parkedWaiveLineText`: `waive <id> (<clause>)`) into the ruling
  textarea -- checking it sends no request, so no finding is ever waived
  by that click alone. Checking appends that line on a line of its own
  (after a newline if the text does not already end in one); unchecking
  removes only that finding's own line (`applyWaiveLine`, a pure text
  transform). Every other byte in the textarea -- hand-typed prose, blank
  lines between paragraphs, indentation, trailing whitespace, another
  finding's waived line -- is left exactly as it was, so a check-then-uncheck
  returns the text byte-identical, an UNTERMINATED last line included
  (cure-01-05: `applyWaiveLine` takes an optional 4th argument, every
  finding's own composed line text, letting it tell an operator's own
  unterminated last line apart from another finding's already-composed
  one -- the only case a plain suffix-strip is ambiguous about). cure-01-01-5
  (B.3-B.5) widens that same fix to the companion case `applyWaiveLine`'s
  4th argument alone cannot resolve: operator prose that ALREADY ends in
  exactly one real newline is byte-IDENTICAL, after `check()` composes a
  line onto it, to prose that had no trailing newline at all before
  `check()` inserted its own separator -- no amount of inspecting the
  resulting string can tell those two histories apart, so a fix that
  always strips one lone trailing newline on `uncheck()` silently ate the
  operator's own byte whenever the text already ended cleanly. The fix
  carries the one bit of real history through a 5th, caller-owned argument
  (`sepState`, an object `renderParkedPanel` allocates ONCE per rendering of
  a question and shares across every waive toggle) that `applyWaiveLine`
  mutates in place -- set only at the instant the composed region grows
  from zero active waive lines to one (recording whether IT inserted a
  separator), and consulted only at the mirror instant it shrinks back to
  zero, so an intermediate toggle (another finding already active, or
  still active afterwards) never touches it; a check-then-uncheck round
  trip, repeated any number of times, returns the text byte-identical
  whether it started empty, unterminated, ending in exactly one newline, or
  ending in a blank line. cure-01-01-6 (B.3-B.4, D.1, DoD 2) replaces
  that activeBefore-counted scheme with a simpler, exact one: sepState is
  now keyed by each composed line's OWN text, recording -- at the instant
  THAT line is inserted, never inferred later from shape -- whether ITS
  OWN insertion had to add a leading separator (the text did not already
  end in a newline right then), so a hand edit typed directly into the
  textarea between two checks (leaving it unterminated again with one
  waive line already active) is tracked correctly instead of being missed
  by a rule that only fired on the very first 0-to-1 transition. Removal
  now always locates a composed line with a boundary-anchored search (a
  real newline, or the start of the text, immediately before it, and a
  real newline immediately after) instead of a bare substring search --
  so a waive line's own text embedded inside an unrelated operator
  sentence ('Do not waive F1 (clause one (#111))' followed by its own
  line's newline and unrelated prose) is never mistaken for that composed
  line and spliced out of the operator's own prose. cure-01-01-7
  (B.3-B.4, D.1, DoD 2) fixes the one case that per-line scheme still
  got wrong: checking two findings, then unchecking the EARLIER one
  first, always stripped that line's own recorded separator even when
  the LATER finding's still-active line now sits immediately after it
  and still needs that exact byte to stay off whatever precedes it --
  merging, say, an unterminated `orig` straight into `waive F2 (...)`
  with no separating byte at all. Removal now strips a line's own
  recorded separator only when nothing composed follows it; when
  something does, the still-active composed line immediately after it
  inherits that debt (`sepState[thatLine] = true`) instead of losing it,
  so THAT line's own later removal -- once nothing follows at all --
  strips the byte this removal correctly left alone. Checking any number
  of findings and unchecking them in any order now always restores the
  exact original bytes once every composed waiver is gone, and every
  remaining composed waiver stays on its own removable line throughout.
  cure-01-05
  (adopted #270 D.14) gives the panel its OWN answer box -- a name field
  (`#parked-rule-name`) and a resizable 12-row ruling textarea
  (`#parked-rule-text`, `Enter` inserts a newline and never submits) --
  INSIDE the panel, right alongside the findings above and the two
  actions below, rather than reaching into the separate Rule section's
  own `#rule-text`/`#rule-name` further down the page; the waive checkbox
  now composes into this panel-own textarea. The answer actions follow,
each naming its own effect in visible text right beside it (never only a
hover title), all posting to `POST /api/runs/<id>/answer` -- a proxy to the
run's own `POST /answer`, the one writer `ralphctl answer` uses (§10.4): a
waive checkbox on every BLOCKING finding (a residual finding carries none)
records the ticked ids as `waive`, and every finding left unticked is
accepted. **`Answer: cure now`** posts `cureRounds` from the panel's
cure-rounds field (`#parked-cure-rounds`, default 1) together with the panel's
own textarea body as the `note` -- byte-for-byte, never trimmed or reflowed
(a body of nothing but whitespace sends no note) -- and the panel's own name
field when it is non-blank. **`Answer: next approach`** posts
`cureRounds: 0`: the run archives this approach and replans the next over the
current tree; the button is greyed out (`disabled`) when no approach is left
(`inputQuestion.approach >= maxApproaches`), and the panel then offers
**`Answer: grant approaches and replan`** instead, which posts `cureRounds: 0`
with `approaches` taken from `#parked-add-approaches`. The panel offers no
resume-without-a-ruling button and never calls `/unpause`: the consequence
list above still states what an unanswered park does (the input timeout's
outcome). The engine's refusal (for instance cure rounds for an accepted
`curable: false` finding) is shown as the status line's `failed: ...`. Every
action reports its own result (or the engine's own failure reason,
`innermostReason`) in a shared status line beneath them, and the
panel's own name/text fields are cleared on a successful answer.
- **Summary card** — state, verdict, phase, approach as `2/3`, iterations,
  duration, the four timing rows `started` (the original start), `resumed`
  (the current episode's start, shown only when the run has more than one
  episode), `wall` (original start to `endedAt`, or to now) and `active` (the
  summed episode wall clock minus `pausedTotalS`, omitted when any episode's
  start is unknown) -- rendered server-side by the same `run_timing` helper
  `ralphctl status` uses and delivered as `timingLines` -- and an explicit provenance row: `live: yes (proxied from container)`
  or `no (on-disk snapshot)`.
- **Usage panel** — total tokens and cost, plus the `byPhase`, `byApproach`
  and `byTier` breakdowns when present (the tier bucket also carries
  `iterations`, a plain per-tier iteration count). The cost cell opens a
  **cost dialog**: the same per-phase/per-approach/per-tier breakdown
  `ralphctl cost` prints, with quoted, derived and unavailable money each
  labelled as such (§8.6).
- **Spend bars** (v0.39, #321) — on a run with spend caps, one bar under the
  summary card per cap: a capped hat's overall cap and, when it has one, its
  per-approach cap each get their own `.spend-bar` (`data-hat`, `data-level`
  `overall` or `per_approach`), a filled track over a `$spend / $cap` line, so
  a hat with both levels shows two. The bars are fed from `status.spendCaps`,
  the very entries `GET /status` serves (read from the live answer when there is
  one, otherwise derived from `job.yaml` and `status.json`'s `spend` with the
  same `spend_caps.run_entries`), worded server-side by `spend_caps.bar_entries`
  into `status.spendBars`: `{hat, kind, level, label, cap, spend, percent,
  notional, text}`, `percent` being spend over cap clamped to 0..100 (the bar turns
  amber from 80% and red when spent). A notional hat's bars say
  `(notional, list-equivalent)`, because its figure is a list price and not a
  bill. A capped provider (v0.40) gets its own bars beside the hat bars, after
  them and before `total`: `kind: provider` (hat and total bars carry `kind:
  hat` and `kind: total`), `data-kind="provider"` on the `.spend-bar`, `hat` the
  provider name and `label` the provider with the hats on it (`aigw-openai
  (worker, review) overall`); the line reads `provider aigw-openai (worker,
  review): $21.40 / $100 overall`, and a provider bar also carries `hats` and
  `inert` (an unused cap says `(unused, inert cap)`). A provider bar is
  notional when any of its hats is. A run with no caps carries neither
  `spendCaps` nor `spendBars` and draws no bar.
- **Task table** — one row per task, each clickable and keyboard-reachable
  (`role="button"`, `tabindex=0`, Enter and Space), opening that task's detail
  in a modal `<dialog>`: `status`, `priority`, `dependsOn` when set,
  `successCriteria` — the text the task is actually judged against — and any
  `validationNotes`. The records are already in the run-detail payload, so
  opening one costs no request. A read served from the last-good payload (§5.3)
  is labelled `stale` with the reader's own sentence, and the table keeps showing
  the plan instead of blinking empty when the `tasks.json` view will not parse.
  A phased plan (§5.3, `phases[]`) groups its rows by plan phase: the payload's
  own `phases` order gives the groups, tasks keep their list order inside a
  group, and each group opens with a header row (`phase-group-header`, the
  phase's `data-phase-id`) showing the phase title, its gate state
  (`gate closed` or `gate passed`) and the review rounds spent (`rounds <n>`).
  Every `.md` entry of the phase's `records` is rendered in that header as a
  link (`a.phase-record`) to the same artifact under `artifacts/phase-reviews/`;
  following it opens the artifact in the artifact dialog, and the `.json` twin
  of a record is not linked. A task with no or an unknown `phase` tag closes
  the table under an unnamed `(no phase)` header. A plan with no `phases`
  renders the flat table, with no group header at all.
- **Iteration timeline** — per iteration: `#N`, absolute local start time,
  phase, `<model> · <harness>` (the bare model for an iteration whose
  `meta.json` records no `harness`) followed by `thinkingDisplay` (`thinking: <level>` or `effort: <level>`; nothing, not even a placeholder, when `meta.json` records neither), an error pill when it failed, and duration once it ended. Each
  row opens an **iteration dialog** carrying that iteration's whole story —
  phase, timestamps, duration, exit reason, tokens, cost and its full rendered
  transcript — byte-identical to what `ralphctl iteration <id> <n>` prints. The
  dialog's and the command's `model:` line ends with `  · <harness>` when
  `meta.json` records one (`harness:   <h>` on its own when there is no model), and then ends with `  · thinking: <level>` or `  · effort: <level>` when it records one (on the `harness:` line, or as its own line when there is neither model nor harness);
  an iteration from before v0.30 prints as it always did. The transcript is
  `output.jsonl`, the pi-shaped events, for a `claude-code` iteration too: the
  raw `output.claude.jsonl` sidecar is not read. `ralphctl status`'s
  `provisioning:` lines suffix every hat line and every tier rung line with
  `[harness]`.
  Rows are newest first. Collapsed (the default at any iteration count) shows
  the 3 newest rows; the older ones sit behind a `show all N iterations`
  disclosure, and the expand/collapse choice persists per section type in
  `localStorage` (`ralphd.collapse.timeline`).
- **Provisioning table** — the collapsed `provisioning` `<details>` in the run
  header holds a `<table>` of the resolved hat → model mapping, built from
  `JobConfig.provisioning_table()` and worded server-side
  (`ui_server.provisioning_table_cells`, delivered as `status.provisioningTable`
  `{columns, rows}`; app.js only places the cell strings). One row per hat:
  `hat`, `model` (the hat's own model, `pi default` when none is configured),
  `thinking/effort` and `harness` (`JobConfig.harness_for(hat)`). `trivial`,
  `normal` and `hard` columns appear only when at least one hat has tier rungs;
  a rung's cell is its model, followed by `(thinking: …)`/`(effort: …)` when
  that differs from the hat's own, and a hat without rungs has empty tier cells.
  The `<details>` keeps its remembered open state
  (`ralphd.collapse.provisioning`). `ralphctl status`'s `provisioning:` block is
  the same mapping as plain lines and is unchanged.
- **Current iteration panel** — beside the live log tail on a wide screen,
  stacked above it on a narrow one. Built server-side (`run_detail`'s
  `currentIteration`, from `status.json`'s `currentIteration`, the in-flight
  iteration's `meta.json` and its task): number and phase (opening the
  iteration dialog), `<model> · <harness>`, effective tier, assigned task id
  and title, which dispatch against that task this is in the current approach
  plus its progress budget, start time, elapsed against the dispatch timeout
  (`iteration_timeout_s`, capped for `reflect`) with a progress bar, tokens
  and cost once `meta.json` has them, the infra-retry note and rate-limit
  wait line, and every pending task still held by a future `deferredUntil`
  (a worker deferral or a re-poll backoff). With no iteration running it says
  why: the run is over, paused, exhausted (naming the budget), waiting on a deferral until a
  given time, or between iterations. Each deferred entry carries an **Undefer
  now** button while the run is live (below).
- **State documents panel** — one row per run document: the worker's `notes.md`,
  `review-findings.md`, `composite-prd.md`, the debt ledger `debt.md` (task 006,
  requirement A.3) and the run's `job.yaml` **with
  secrets redacted**, each opening its body in a dialog. A document that was
  never written is listed as such rather than omitted: absence is an answer.
- **Artifacts section and browse modal** — the run page's artifacts section is
  a summary: the artifact count, quick links to the `ARTIFACT_ALIASES`
  artifacts that exist (each opens its text in the shared dialog) and a
  "Browse artifacts" button. The count and the alias links come from `GET
  /api/runs/<id>/artifacts-summary` → `{runId, count, capped, aliases,
  notice}` (`state.artifact_summary`): a directory walk that stops at
  `ARTIFACT_SUMMARY_COUNT_CAP` files (`capped` is then `true` and the count a
  lower bound, shown as `N+`) plus one `stat` per alias, never a file open or
  sniff. The run-detail poll calls only that route; it never fetches the
  artifact list. The button opens a modal that fetches one page of one
  directory on open (the artifacts root's direct children, `top=1`) and
  nothing else, and fetches again only on an operator act: entering a
  directory or a breadcrumb, searching, paging, previewing a file. A search
  box is backed by `q` (a flat search of the whole tree from the root, a filter
  of the directory's children inside one); the pager walks past `limit`
  (200). Selecting a file opens a preview pane from the text view: text,
  markdown and json are shown as text; an image is an `<img>` whose `src` is
  the raw byte route, chosen from the server-sniffed `kind` and never a
  filename's extension; an html file is an `<iframe sandbox>` whose `sandbox`
  attribute is empty, carrying neither `allow-scripts` nor `allow-same-origin`;
  a capped preview shows the server's `truncationNotice`; a file no preview
  handles shows the server's `pull` wording. Every file row and the preview
  carry a download link to `artifacts-download`. `app.js` carries no
  client-side extension list of its own.
  The hub serves four artifact routes, all on-disk, all resolving the name
  through `state.artifact_relpath` alone (no second resolver): `GET
  /api/runs/<id>/artifacts?offset=&limit=&q=&dir=&top=` is one page,
  `{total, offset, limit, entries}`, whose entries carry `path`, `size`,
  `mtime` and a `kind` derived from the file name's extension alone
  (`image`, `markdown`, `json`, `html`, `text`, else `binary`), `limit`
  defaulting to 200 and clamped to 1000; `q` keeps the entries whose relative
  path contains it, case-insensitively; `dir` lists one directory's direct
  children (`top=1` does the same for the artifacts root), its subdirectories
  first as entries of kind `dir` carrying `fileCount`. The listing stats files
  and never opens one. `GET
  /api/runs/<id>/artifacts/<path>` is the text view: it reads at most
  `ARTIFACT_PREVIEW_MAX_BYTES` (1 MiB) in total, kind sniff included, and answers `content`, `truncated`
  (true when the file is larger, with the worded `truncationNotice`) and the
  full size in `bytes`; a file no
  preview handles (binary, image) answers its sniffed `kind` and size and no
  `content`, and images keep the `ARTIFACT_INLINE_MAX_BYTES` cap on
  `artifacts-raw`. `GET /api/runs/<id>/artifacts-download/<path...>` streams
  the whole file, of any size or kind, with `Content-Disposition: attachment`.
  A name containing `..` (also as `%2e%2e`), a leading `/` or a NUL is refused
  with `404` by every route that takes a name.
- **Router calls panel** — behind a native `<details>`/`<summary>` disclosure
  (task 022, P, #80), this run's own router decisions: `GET /api/runs/<id>/
  router` → `{runId, routerCalls: [...]}`, the very entries `ralphctl router
  <run> ls` prints, each labelled `chargesIteration: false` so a router call
  is never mistaken for a work iteration -- the router decides which of a
  state's legal edges to take when more than one is legal (§4, §9.4); it opens
  no `iterations/NNNN/` directory of its own and spends no approach. A run
  that never reached a router-ambiguous state (every shipped run, today --
  `transitions.ROUTER_FALLBACK` is `{}` by design) shows the panel's own
  empty-state sentence instead of nothing.
  Each entry has the element id `router-call-<index>` (its own 1-based
  `index`). A timeline row and the iteration dialog of an iteration whose task
  the router selected carry a "router call" link: `run_detail` sets
  `routerCallIndex` on that iteration's row only (and `GET /api/runs/<id>/
  iterations/<n>` on that iteration's payload), taken from the `iteration` field
  of the `task_selection` `router.decision` event, and clicking the link opens
  the router panel, scrolls to the entry and highlights it. An iteration the
  router did not select for, and every iteration of a run whose events carry no
  `iteration`, has no `routerCallIndex` and shows no link.
- **Approach history panel** — every previous approach `_archive_approach`
  copied into `approaches/NN/` before the loop started the next one, most
  recent last, each row its own archived task counts (never the live plan's)
  taken straight from that approach's OWN `tasks.json` — the same reader
  `ralphctl tasks <run> --approach N|--all` uses, so the two can never list a
  different set of approaches or disagree about one's counts. Expanding a row
  opens that approach's full task table plus its frozen `notes.md`/
  `review-findings.md`, shaped exactly like the state-documents panel's
  entries (absence is `(not written)`, never an error). A run still on its
  first approach shows no history at all rather than an empty panel.
- **PRD dialog** — a *view PRD* button fed by the run's PRD endpoint, which
  proxies the live route and falls back to the run dir, so it works for a dead
  run too. Which file counts as "the PRD" — `composite-prd.md` when the engine
  composed one, else `prd.md` — is decided by the one shared helper
  `ralphd.engine.state.prd_path` that the engine's own route uses, so the live
  and on-disk answers can never disagree. A run dir with no PRD answers with
  the single line `(no PRD recorded)` rather than an empty string.
- **Steering form and history** — the form posts to the hub's steer endpoint
  (`POST /api/runs/<id>/steer`). With the `apply now` checkbox left
  unticked the hub forwards `{"message": ..., "name": ...}` to the run's
  live `POST /steering` and reports the created file name back; ticking it
  (`now: true`) forwards only `{"message": ..., "name": ...}` to `POST
  /interrupt` instead, and the hub passes that route's own status code and
  body (including `target`) through unchanged rather than reshaping it --
  an engine rejection such as `409` included; only an unreachable run
  answers the hub's own `503` -- the SAME mechanism
  `ralphctl steer --now`/`ralphctl interrupt` drive, never a second one.
  The two `POST /interrupt` 200-shape reports ("a running iteration was
  signalled" / "an idle loop was woken") are spelled out in exactly one
  place, `web/interrupt-wording.json`, and the checked form shows whichever
  one the response's `target` names. Under it, every message the run has
  received, oldest first, with its
  arrival time and a `pending`/`applied` pill, each opening its full body in a
  dialog. A message queued from the form appears immediately rather than after
  the next poll, and flips to `applied` at the iteration boundary that consumed
  it. `#steer-message` (v0.26 task 010, #270) is a resizable `textarea` of
  about 8 rows, not a single-line `<input>` -- operator prose that can run
  to several paragraphs -- so `Enter` inserts a newline instead of
  submitting; only the form's own button submits. `#steer-name` (the
  message's optional `--name`) is unchanged, and the `apply now` checkbox
  (`ralphctl steer --now`) is labelled with its cost (#161): the label
  reads `apply now (cost: interrupts the running iteration -- its
  uncommitted work is lost; an idle loop is only woken; a running plan
  review is re-asked in place for free the first time, but a second
  interrupt in a row over a fresh, unworked plan spends a revision and
  re-ingests every task pending)`. cure-01-05 (adopted #270 C.12): that
  last clause discloses #161's existing plan-review cost with its real
  conditions -- a single interrupt of a running `plan_review` iteration is
  re-asked in place with no revision spent
  (`test_steer_now_against_a_running_plan_review_iteration_keeps_todays_
  161_cost`), exactly as a single `planning` interrupt retries in place
  (`test_steer_now_against_a_running_planning_iteration_keeps_todays_
  retry_in_place`); only a SECOND interrupt in a row over a fresh,
  not-yet-worked plan spends a revision and re-runs `planning`, which
  re-ingests every task `pending` off the fresh proposal
  (`test_steer_now_twice_against_a_running_plan_review_still_spends_a_
  revision`, all in `tests/component/engine/test_transitions.py`). The label names that
  cost rather than changes it; interrupt/rejection semantics themselves
  are untouched.
- **Ruling form** — `#rule-text` (v0.26 task 010, #270) is a resizable
  `textarea` of about 12 rows (grown from 4), for the same reason and with
  the same `Enter`-inserts-a-newline/button-submits behaviour as the steer
  textarea above; `#rule-name` is unchanged. The form posts to the hub's
  `POST /api/runs/<id>/rule`, which forwards to the run's live `POST
  /rule` verbatim -- both routes are pure JSON proxies, so a multi-line
  message submitted through either textarea reaches the engine
  byte-identical to the same text sent with `ralphctl steer --file`/
  `ralphctl rule --file`. This section is separate from, and unaffected
  by, the parked panel's OWN `#parked-rule-name`/`#parked-rule-text`
  answer box above (§11.3's parked-panel paragraph) -- posting through
  either one reaches the SAME `POST /api/runs/<id>/rule` route.
- **Undefer now** — a deferred task's task-table row and its entry in the
  Current iteration panel's deferred list each carry an **Undefer now** button
  while the run's API answers (a dead run's on-disk snapshot shows none) and
  the run payload's `undeferAvailable` is `true`. That boolean is computed by
  the one dotted-version helper in `cli/versions.py` from `engineVersion`: it
  is `false` only for a well-formed version older than 0.31.0 (`true` for
  0.31.0 and later and for an absent or malformed version), and a run whose
  engine predates 0.31.0 shows no button; `app.js` does no version arithmetic.
  It posts `POST /api/runs/<id>/tasks/<task>/undefer` (#292), which forwards
  (empty body) to the run's live `POST /tasks/<task>/undefer`, the SAME engine
  route `ralphctl undefer` calls; never a host-side write. The engine's status
  and body pass through (`404` unknown task, `409` job finished or task not
  deferred) and the button shows the server's message, except a `404` whose
  body is the engine framework's bare `{"detail": "Not Found"}` (the run's
  engine has no undefer route): the hub answers that `404` with a `detail`
  reading "this run's engine (v0.30.0) predates undefer (0.31+); resume it on
  a newer image to use it" (the version comes from `status.json`'s
  `engineVersion`, parsed and compared by the one dotted-version helper in
  `cli/versions.py`; the parenthesis is omitted when it is absent, malformed
  or not older than 0.31.0); `503` (with an `error`)
  when the run's API is unreachable; `404` for an unknown run. The `deferred
  until` pill disappears once the loop applies the release. A successful POST
  makes the open run-detail view reload at once and drops its `304` streak (so
  the poll is back at the 4 s cadence instead of waiting out a 20 s back-off
  interval); the back-off rule itself is unchanged.
- **Unpause proxy** — `POST /api/runs/<id>/unpause` (task 006) forwards
  (empty body) to the run's live `POST /resume`, the SAME engine route
  `ralphctl unpause <run-id>` calls, so there is no second unpause
  mechanism: an operator pause (`ralphctl pause`, the only `paused`
  state the engine writes)
  the run page shows is released through this one route, never a
  hub-owned copy of the pause/resume logic. `404` for an unknown run,
  `503` for an unreachable one, the engine's own status code passed
  through otherwise.
- **Degraded card** — `health: degraded`/`infraWait` set produces a distinct
  `.card.degraded` carrying the attempt number, phase, error, the episode's
  wait against the outage budget, and a countdown to `nextAttemptAt` ticking
  every second, plus a **retry now** button doing exactly what `ralphctl retry`
  does. The button appears only while a backoff wait is pending *and* the run's
  API is reachable; on a dead run the card says `read-only on-disk snapshot`
  and offers none. The engine's status code is passed through, notably its
  `409 not waiting on an infra fault`, so the UI can say "nothing to wake"
  instead of reporting a generic failure. The badge itself opens a **fault
  dialog**: `ralphctl fault`'s explanation of what went wrong, which signals
  classified it (§8.3) and what the loop did about it.
- **Container-gone warning** — a run recorded `starting`/`running` whose API
  has stopped answering gets `.card.warning` (one CSS rule shared with
  `.card.degraded`) plus a `.container-gone` block pointing at
  `ralphctl repair <run-id>` for the authoritative docker-side diagnosis. The
  hub only knows the API stopped answering — it never consults docker — so it
  names the command that can. Without this block the only hint would be the
  `live: no (on-disk snapshot)` row, which reads identically for a finished run
  that is unreachable by design.
- **Failed reflection** — `reflection: failed (<error>)` on a `.reflect-failed`
  line, in the same wording `ralphctl status` uses and for the same reason: the
  failure leaves `state`, `verdict` and `reason` untouched.
- **Delete affordance** — a **finished** run can be deleted from here, which is
  the browser end of `ralphctl rm --force`: the button is enabled exactly when
  the server says the deletion would be accepted (`deletable`, with the refusal
  sentence when it would not), and pressing it opens a confirm dialog that
  requires the run id to be **typed back** before `DELETE /api/runs/<id>` is
  sent. A non-terminal run is refused by the server, not merely hidden by the
  UI, and the deletion runs through the CLI's own removal code rather than a
  second implementation.

Only one dialog exists at a time and closing it removes it, so the refresh
loop running behind it — 4 seconds normally, backed off to 20 once the poll
settles (above) — cannot accumulate copies. Every dialog body is built
from text nodes — the strings in them are agent- and provider-authored — and is
formatted by the *server*, using the same modules `ralphctl` prints with, so the
browser displays exactly what the terminal shows.

### 11.4 Live transcript

The detail view carries a transcript tail, requested with `?tail=200`: the
last `tail` *rendered* lines — the same contract as `logs -N` — rendered by
the exact same `ralphd.cli.log_render` renderer `ralphctl logs` uses (with
`tty=False`, so no ANSI and no carriage returns). This is a **bounded indexed
read** whenever a usable index covers it: the server first reads the run's own
per-iteration render indexes (`render_index.json`, via
`ralphd.render_index.bounded_tail`) straight off disk, walking backward across
as many earlier indexed iterations as `tail` needs; the *rendering and
walk-back* work this does is proportional to `tail`, not to the run's history
or to silent transcript, but `load_index` reads each of those per-iteration
`render_index.json` files whole (see below), so the index-read cost is
proportional to the number of raw transcript lines before the tail in every
iteration the walk touches, silent lines included, at about 20 bytes per raw
line — not to `tail` alone. A `GET /logs?tail=1` probe of the container's API
then only decides the `live` flag. When no usable index covers the request — a cold run with no index yet,
or an index the witness refuses — the fast path answers `None` and an
uncapped **correctness scan** takes over instead: it asks the container for a
bounded `GET /logs?tail=<bound>` (the on-disk merge with the same bound when
the API is unreachable), re-asking with a growing bound until enough rendered
lines exist, then trims to the last `tail` rendered lines. This growing-bound
fallback has no byte cap, and — unlike the indexed path — it can end up
asking for and rendering the *entire* available transcript even for a small
positive `tail`, exactly as `tail=0` does, when enough of the transcript is
silent or unindexable that no smaller bound yields the requested rendered-line
count; the render itself is still exact either way. When that scan was
expensive it caches an index built off the on-disk transcript in the hub's own
memory (never in the run dir), so a second request against the same iteration
with an unchanged transcript identity -- the same inode, size, `mtime` and
`ctime` -- takes the bounded indexed read instead of repeating the scan. A
same-size rewrite or replacement keeps the size but changes that identity, so
it invalidates that one iteration's entry and is rescanned. The cache is kept
per iteration: when a tail spans several cold iterations and only one of them
grows, is rewritten or is replaced, only that iteration's own entry is rebuilt,
and every unchanged iteration the same tail needs is served from cache, never
rescanned merely because a different iteration changed. `tail=0` is the one request that is EXPLICITLY for the whole transcript
(`GET /logs`, unconditionally) — it is not the only path capable of reading
all of it, since the cold-scan fallback above can reach the same result for a
positive `tail` too. The response, `{"live": bool, "lines": [...]}`, is never
an error.

**The read side's whole-call byte cost, index reads included, stays at or
under 1,000,000 bytes for the fixtures this is measured against (task 013,
v0.27 requirement D.1, #275).** `load_index` reads `render_index.json` whole
on every call (it validates the whole document before trusting any of it),
so the index-read cost is proportional to the number of raw transcript lines
before the tail, silent lines included, at about 20 bytes per raw line — not
to the tail length. `tests/component/hub/test_tail_whole_call_read_bound.py` measures a
tail request through `ui_server.rendered_log_lines` — counting every byte it
reads off any file: the transcript, `render_index.json` and any other side
state (`collapse_index.json`, `meta.json`) — on the live `/logs` surface and
the on-disk fallback alike, on the first and on a repeated request, for PRD
Q's canonical fixture (`gap_count=1,000`, no prelude) and both of its
silent-prelude depths (`gap_count=10,000`, prelude 1,000/1,700), staying at
or under 1,000,000 bytes for exactly those fixtures, with the lines returned
equal to the full renderer's last *N* lines exactly; the bound is not stated
for transcripts or histories beyond what that test measures. `tests/component/hub/test_live_logs_prefix_read_bound.py`
measures the identical bound at an arbitrary
PREFIX of either named fixture, not only at the exact byte a real subprocess
happens to publish at: PRD Q's canonical fixture and both silent-prelude
depths, each truncated one line short of its own full transcript and to 35%,
60%, 83% and 97% of its own raw line count, on both surfaces, first and a
repeated request, once against the live writer's own published index for
that exact prefix (`LiveRenderIndex.append`/`.flush` fed one raw line at a
time, no final forced flush, exactly `pump()`'s own cadence) and once
against `write_index`'s from-scratch rebuild of the identical bytes, and
each of those both with no `collapse_index.json` at all and with a finished
iteration's `collapse_index.json`, written over the whole fixture, left on
disk stale for the prefix (plus, on the live surface, that same finished
index truncated mid-file or re-versioned) — every one of those reads also
stays at or under 1,000,000 bytes and renders the full renderer's own last
*N* lines of that exact prefix exactly. The live `/logs` handler's bounded
reader (`log_merge.merge_entries_tail`) treats a `collapse_index.json` that
exists but fails to validate as the cue to resolve its cut's collapse seed
exactly; it asks `render_index.resolve_flags_at_offset` first, which answers
the three flags off a validated render index's checkpoints (one `bisect`,
plus a read of only the unindexed gap between the last checkpoint at or
before the cut and the cut itself) and only when no render index validates
does `collapse_index.resolve_flags_at_offset`'s scan of every byte before the
cut run. That consultation holds the render index to every structural check
and its stat-only identity/provenance witness but skips `load_index`'s
windowed byte re-verification (`load_index(..., verify_bytes=False)`), since
the three flags are all it takes from the index. The file
therefore uses a compact encoding (`version` 5,
`render_index.encode_index`/`decode_index`): every distinct checkpoint render
state is stored once, in `states`, and `checkpoints` is an object of four
parallel integer arrays — `byteOffsetDeltas` and `renderedLinesDeltas` (each
checkpoint's byte offset and rendered-fragment count as a delta from the
previous checkpoint), `stateIds` (the checkpoint's position in `states`) and
`lineCrc32` — about 20 bytes per raw transcript line instead of one JSON
object carrying a full state copy per line (the 0.26 shape, `version` 4,
which cost ~3 MB for the silent-prelude fixtures and is now refused like any
other wrong version, so a reader falls back exactly). The density is still
one checkpoint per raw line, and the decoded in-memory index is the same
list of `{byteOffset, renderedLines, state, lineCrc32}` checkpoints every
reader and the hub cache use. A document whose columns are missing, of
unequal length, non-integer, or name a state that does not exist is refused.
The transcript format (`output.jsonl`) is unchanged.

**Each distinct state in `states` is itself stored incrementally (task 004,
PRD v0.27 requirements D.2/D.3, #275).** `new_render_state()`'s `tool_args`
and `tool_pending` dicts hold one entry per in-flight `toolCallId`; storing
every distinct state above in FULL costs O(distinct states) *for the dedup*
but O(one state's own size) *per entry*, and that size itself grows with
however many tool calls are open at that point — a transcript with many
`tool_execution_start` events never matched by their `tool_execution_end`
therefore costs O(distinct states²) bytes in total, not O(distinct states).
`render_index._encode_states` stores the FIRST entry of a `states` array in
full and every later entry as a diff (`_diff_state`) against the entry
immediately before it in that same array — `tool_args`/`tool_pending` diffed
key by key (`{"add": {…}, "del": […]}`, only the sub-keys that changed),
every other key as a whole value only when it changed. `_decode_states`
(`_apply_state_patch`) is the exact inverse, and it validates the whole
encoding before applying any of it: the first entry must be a well-shaped
full state, and each patch may name only render-state keys, each
`tool_args`/`tool_pending` entry exactly `{"add": <object>, "del": <array of
strings>}` (every added `tool_pending` value a `[name, args]` pair) and every
other entry a well-typed value for its key. A patch that is valid JSON but not
that shape -- a `del` member that is an array or an object, say -- makes the
encoding unusable index state rather than an exception: a malformed
`render_index.json` is refused like any other malformed index, so the call
takes the exact fallback above, and a malformed tail shard drops only the tail
extension, leaving MAIN's own coverage usable. A `render_index.tail.ndjson`
shard's own `states` array is local to that one batch, so its first entry
diffs against `base_state` — the checkpoint immediately before the batch,
from MAIN's own last-published checkpoint or the previous shard's own last
one — rather than resetting to a full copy at every shard boundary, which
would otherwise reintroduce the same O(distinct states²) cost split across
shards instead. One more open tool call now costs one new `tool_pending`
entry's own bytes, on every event shape a transcript can carry, not a fresh
copy of every entry already open.

**The write side of that index is bounded too (task 012, v0.27 requirement
D.2, #275).** The engine's own live writer (`render_index.LiveRenderIndex`,
fed one raw line at a time by `engine/runner.py`'s `pump()` while an
iteration is still running) periodically rewrites `render_index.json` from
its whole accumulated snapshot. Publishing that rewrite at a FIXED
interval made the total cost of every publish across a whole iteration
quadratic in the transcript's own line count (each rewrite costs O(total
checkpoints so far), and there are O(N) of them). The writer instead
schedules its next publish geometrically -- not due again until the
checkpoint count has at least doubled since the last one, or grown by the
base batch size, whichever needs more lines first -- so the total
checkpoint records and bytes written across a whole iteration grow at most
linearly (a small ~2x constant) in the transcript's own final line count.
Between MAIN publishes the writer appends a `render_index.tail.ndjson`
shard every `LIVE_FLUSH_EVERY_LINES` checkpoints, and it appends that batch
on a call where a MAIN publish also falls due too, BEFORE the publish
deletes the tail file, so every checkpoint reaches the tail exactly once at
that fixed cadence whatever MAIN's schedule does. Summed across
`render_index.json` and `render_index.tail.ndjson` together, doubling the
line count at most doubles the total checkpoint records written plus
`LIVE_FLUSH_EVERY_LINES` records (the geometric series' own first term),
and at most doubles the total bytes plus a fixed allowance, on every event
shape a transcript can carry (`tests/component/hub/test_render_index_linear_writer.py`),
because the incremental state encoding above keeps one more distinct
state's own cost bounded too, not only how often the writer republishes.

**Rendering is server-side, and there is exactly one renderer.** `app.js`
receives finished lines and displays one per element; it implements no
event-to-text rules of its own. That is what guarantees the hub and
`ralphctl logs` agree line for line, including collapsing a many-delta thinking
block to exactly one `[thinking…]` marker. A client-side reimplementation
appends one element per delta event and drifts from the CLI the moment either
side changes.

When the run's API is not reachable, `live` is `false` and the lines come from
the on-disk transcript merge — the very same merge the engine serves from
inside the container — so a dead run's log stays readable in the hub. Only
*following* needs a live container. `app.js` labels such a tail
`(on-disk snapshot — the run's API is not reachable, not following)`, in the
same wording style as the summary card's `live: no (on-disk snapshot)` row. A
run with no transcript at all yields the single line `(no transcript yet)`,
from the same constant `ralphctl logs` prints, never an empty array.

### 11.5 Rendering rules

Two disciplines hold everywhere in the bundle, and both are the difference
between a correct display and a confidently wrong one.

**Cost is rendered from `costDisplay` and never re-derived in the browser.**
The server adds a `costDisplay` string — produced by the shared
`ralphd.engine.state.format_cost` — to the usage total and to every `byPhase`
and `byApproach` bucket, leaving the raw `costUSD`/`costStatus` fields untouched
beside it. `app.js` prefers that string:

```js
const costText = usage.costDisplay ?? (cost != null ? "$" + Number(cost).toFixed(4) : null);
```

Some gateways bill tokens and quote no price, which ralphd records as *unknown*
rather than zero, and `Number(...).toFixed(4)` turns an unknown into a confident
`$0.0000` — which is how an unknown cost becomes a free one in the operator's
head. Only the server-side formatter knows the difference between unknown,
mixed, derived (`~$0.45 derived`) and genuinely zero, so only it may produce
the string. The same rule governs absolute times: the server sends
`startedAtLocal`, `endedAtLocal` and `updatedAtLocal` next to — never replacing
— the ISO fields, and the browser displays them rather than reimplementing the
format, keeping the ISO values for sorting and machine use.

**Payload text is inserted as text, never as markup.** The `h()` helper in
`app.js` appends every string child as a `document.createTextNode`; the PRD
dialog, the task dialog and each transcript line (one `.lg-line` element apiece)
are written with `textContent`. `innerHTML` is not used for payload text
anywhere. PRDs, task success criteria and agent transcripts are agent- and
operator-authored prose from outside the page's trust boundary; rendering them
as HTML would both invite injection and mangle the `<`-heavy, backtick-heavy,
fenced-snippet text the operator opened the dialog to read.

Redaction happens upstream of both surfaces: secret values are scrubbed at
write and serve time, so a `bash` command or file path shown in a rendered
line is exactly what a `--raw` reader already sees. Neither the pretty renderer
nor the hub is a new exposure surface.
## 12. Artifacts and notifications

A job produces two kinds of output: the code it changed (in the workspace, under
the operator's own version control) and everything it wants the operator to
*read*. The second kind lives in one directory, `artifacts/`, inside the run
dir. That separation is what makes "the job is over, what did it actually
produce" answerable without reading a transcript.

### 12.1 The artifacts directory

`<run-dir>/artifacts/` is created unconditionally when the run dir is
initialised, alongside `steering/`, `iterations/` and `approaches/` — so it exists
(empty) even for a job that never writes one file, and no surface has to
distinguish "missing" from "empty". Because the whole run dir is bind-mounted at
`/run/ralphd` in the container, everything written there is visible host-side at
`~/.ralphd/runs/<run-id>/artifacts/` the instant it is written, while the job is
still running.

**The agent owns it; the engine writes two things there.** Every phase
prompt carries the path in its `Job context` block (`- Artifacts directory:
<path>`), and the worker prompt states the rule from both sides — "Do not touch
the run state directory except tasks.json, the notes file, and the artifacts
directory" and "Put anything the operator should see (reports, screenshots,
logs) in the artifacts directory". The engine-written files under
`artifacts/` are `reflection/FAILED.md` (§12.2) and the run-record pair below
(v0.18 requirement B.1, #140).

| path | writer | content |
| --- | --- | --- |
| `artifacts/reflection/report.md` | reflect iteration | the post-mortem; its existence is the reflect phase's success condition |
| `artifacts/reflection/suggestions.diff` | reflect iteration | a unified diff of proposed prompt/skill edits, never applied by the loop — only ever by an operator's explicit `ralphctl suggestions <id> apply --yes` (§10.1) |
| `artifacts/reflection/FAILED.md` | engine | written only when the reflect phase produced no report, and removed again as soon as an attempt produces one (§12.2) |
| `artifacts/run-record.json` | engine | the run's own terminal record, machine-readable (below) |
| `artifacts/run-record.md` | engine | the SAME record, rendered for a human (below) |
| `artifacts/reports/*.md` | agent | a report the PRD asked for; only a `*-petitions.md` file is read back (§12.3) |
| `artifacts/screenshots/**` | agent | browser-driven verification of a UI change |
| anything else | agent | logs, samples, gate records — free-form by design |

**Reading it back.** The hub's run page shows the count and the alias links
from a bounded, contents-free summary (§11: `artifact_summary`) and opens a
browse modal that lists the tree one bounded page of one directory at a time
(`artifact_listing`, extension-derived `kind`, no file opened), previews a text
file through the 1 MiB `ARTIFACT_PREVIEW_MAX_BYTES` cap (`artifact_entry`
carries `truncated: true` and the full size when the file is larger), serves an
image under `ARTIFACT_INLINE_MAX_BYTES` (5 MiB), and hands out any file whole
as an attachment (`artifact_download`). Every one of those resolves its name
through `artifact_relpath`, the one guard.

**Markdown previews (v0.43 requirement D.1).** The hub renders a `.md` preview
(`kind: markdown`) as DOM instead of a `<pre>` text node. The renderer is
**in-repo** (the `md*` functions in `web/app.js`), not a vendored library:
the safety boundary is the DOM builder, and a vendored parser would put a third
party's output rules between agent text and the page, and a new asset (and a
runtime dependency, or a pinned copy to keep current) for a dialect this small.
It tokenises the markdown, then builds nodes with `h()` for exactly these
elements: h1-h6, p, em, strong, code, pre, ul, ol, li, blockquote, table, thead,
tbody, tr, th, td, hr, a, img and br. No agent text reaches `innerHTML`,
`outerHTML`, `insertAdjacentHTML` or `document.write`; raw HTML and `&entity;`
text have no meaning to the tokenizer and show as the literal characters.
Syntax is what the golden fixtures pin: ATX headings, paragraphs, emphasis,
strong emphasis, inline code, fenced code, lists, blockquotes, pipe tables,
rules, links and images. A link becomes an `a` only for `http:`, `https:`,
`mailto:` (these carry `rel="noopener noreferrer" target="_blank"`) or a
relative path, which resolves against the previewed file's directory and opens
that artifact in the artifact view; a path that resolves outside the artifacts
root, any other scheme, a `//host` or `/rooted` path and any destination holding
whitespace or control characters show as the text they were written as. An
image is built only for a relative path, which resolves the same way and is
served by the artifact raw route (sniffed images only; a file that is not one
falls back to its text). With no artifact base (a dialog that is not an
artifact) a relative link or image shows as literal text. `HUB_CSP` is
unchanged (`script-src 'self'`, no `'unsafe-inline'`) and the package gains no
runtime dependency.

**JSON previews (v0.43 requirement D.1).** A `.json` preview (`kind: json`)
is parsed with `JSON.parse` and shown as a pretty-printed tree of `<span>`s
(`renderJsonPreview` in `web/app.js`): `json-key`, `json-string`,
`json-number`, `json-bool` and `json-null` tokens are text nodes inside spans,
coloured by the `--json-*` variables in `web/style.css` (a light palette, and a
dark one under `prefers-color-scheme: dark`; the tree paints its own
background so either palette stays legible). Each output line is one
`span.json-row` indented by its nesting depth (the `--json-depth` CSS
variable, set through the CSSOM, which `style-src 'self'` allows); the indent
is not text, so a deeply nested file under the limit stays linear in size, and
the tree is built with an explicit stack, so no depth `JSON.parse` accepts is
too deep to show. A `.jsonl` preview does the same
one record per line; a line that does not parse -- a blank or whitespace-only
line included -- is kept raw behind a `(not valid JSON)` marker (only the empty
segment after a final newline is not a line). The preview stays the raw `<pre>` text, with no
error dialog, when the server truncated it (the `truncationNotice` stays), when
the file is larger than 256 KiB, and when the JSON is invalid (or a `.jsonl` is empty); nesting depth never sends it raw. No agent text reaches
`innerHTML` here either. `ralphctl artifacts <id> show`
prints the same capped view, naming the cap when it applied; `pull` copies
whole files.

**Rendered/raw toggle (v0.43 requirement D.1).** A markdown or parsed-JSON
artifact preview, and the PRD, state-document and reflection-report dialogs,
carry a toggle button (`.preview-toggle`, its `data-preview-toggle` names the
view shown). The choice is remembered per viewer in `localStorage` under one
key, `ralphd.preview.mode` (`raw` or `rendered`; absent, unreadable or no
storage means `rendered`), so it survives a reload and applies to every such
surface. The raw view is the 0.42 view: the text in a `<pre>`. A dialog
renders only markdown documents (`.md`), with no artifact base, so a relative
link or image there is literal text; `job.yaml`, any other non-markdown
document and a preview that stays raw (truncated, oversized, invalid JSON, any
other extension) have no toggle and are never rendered.

**The run record (`run_record.py`, v0.18 requirement B.1, #140).** Neither
file is agent-produced, and neither is faulted for omitting or predating
anything a closing report claims (requirement B.2) -- it is the engine's own
account of the run, built only from files the engine itself owns
(`status.json`, `approach-metadata.json`, `petition-adjudications.json`,
`debt.json` (task 006, requirement A.3), the
steering ledger, `CONFIG_DIR/amendments/`, the archived `approaches/NN/`
findings sidecars) and never from a hat's live reasoning. `write_run_record()`
writes both files together, atomically, at every entry to `finishing`
(`LoopSupervisor._finish()`) and again on the later terminal transition that
promotes a recorded `finishing` write (`_promote_finishing_state()`/
`_promote_recorded_finishing_state()`), so a run that dies between `finishing`
and its true terminal state still leaves a record matching whichever write
actually landed. `build_run_record()` returns the JSON shape (identical to
`run-record.json`); `render_run_record_markdown()` renders the SAME record
for a human, one markdown section per entry in `RECORD_SECTIONS` so a field
added to the JSON without a renderer for it fails a test rather than quietly
going unrendered. Its top-level sections:

| section | content |
| --- | --- |
| header (`runId`/`generatedAt`/`state`/`verdict`/`reason`/`approach`/`maxApproaches`/`startedAt`/`endedAt`/`engineVersion`) | the run's own identity and terminal facts, lifted straight off `status.json` -- `engineVersion` (v0.21 requirement F.5, task 031) carries F.4's `status.json` field into both `run-record.json` and `run-record.md`, so a removed container does not take the answer with it |
| `usage` | `iterationsUsed` plus the full usage block: per-direction token fields and the `byPhase`/`byApproach`/`byTier` breakdowns (task 035, requirement B.1), never recomputed here -- `LoopSupervisor._accumulate_usage` is the one place that adds anything up |
| `approaches` | one entry per approach the run ever planned, oldest first: task tally, and each judge channel's (`review`/`verdictGate`) verdict with explicit `blocking`/`residual` arrays. Every entry reads the engine-owned per-approach metadata in `approach-metadata.json` FIRST (task 035) -- written the moment that judge's verdict was decided, so it survives approach archiving -- and falls back to the judge's optional findings sidecar (`review-findings.json`/`verdict-gate-findings.json`) ONLY for an approach judged before that metadata existed; each entry's `source` field (`"engine-metadata"` vs `"findings-sidecar"`) says which |
| `petitions` | every CONFIRMED impossibility-petition adjudication this run recorded (`petition-adjudications.json`), plus a `tampered` flag |
| `steersConsumed` | every steering message this run actually consumed (§4.6) |
| `operatorRulings` | every ruling found under `<config_root>/amendments/` |
| `notifications` | every `notification.sent` event the run emitted -- a failed send emits the distinct `notification.failed` event instead (task 009, requirement B.1, #197) and never appears here |
| `planPhases`, `taskListing` (phased plans only) | PRD v0.37 requirement E.3 (#313): each plan phase's title, gate state, rounds and record paths (the `## Plan phases` section), and the task listing with a phase column (the `## Tasks` section). Both keys are absent, and neither section is rendered, on a plan without `phases`; they are declared in `run_record.PHASED_RECORD_SECTIONS`, apart from `RECORD_SECTIONS` |

Tests: `tests/component/engine/test_run_record.py` (the module's own unit tests, one per
section-builder) and `tests/component/engine/test_run_record.py`
(a succeeded run and a run with an archived rejected approach, asserting the
record's own key set equals `RECORD_SECTIONS` and that every section renders).

Host-side access is a plain filesystem read, never an API call:

```
$ ralphctl artifacts <run-id> ls
     11147  reflection/report.md
      8514  reflection/suggestions.diff
     19904  reports/issue-traceability.md
$ ralphctl artifacts <run-id> pull ./out
artifacts copied to ./out
```

`ls` walks the tree recursively and prints size + path relative to
`artifacts/`, sorted, or `(no artifacts)`. `pull <dest>` (default `./artifacts`)
copies the tree with `copytree(..., dirs_exist_ok=True)`. **Both work on a dead
run**: nothing goes through the container's HTTP API, so artifacts survive the
container exactly as long as the run dir does. `ralphctl rm` deletes the run dir
and the config dir together, artifacts included — pull first.

#### Artifact kinds (task 022/023, issue #54)

An artifact is an arbitrary file the agent wrote, and the two surfaces that show
one (`ralphctl artifacts`, the hub's Artifacts panel) need to answer the same
question before rendering it: can this be printed, previewed, or neither. That
answer — `state.ARTIFACT_KIND_TEXT`, `state.ARTIFACT_KIND_IMAGE` or
`state.ARTIFACT_KIND_BINARY` — is decided **once**, server-side, by
`ralphd.engine.state._artifact_kind`, from the two sniffs `artifact_entry`
already runs over the file's leading bytes, and travels to both surfaces as
the entry's own `kind` field. Neither surface, nor the code that builds either
one, ever branches on a filename's extension: a file named `screenshot.png`
whose bytes are actually a ZIP (`PK\x03\x04`) is `ARTIFACT_KIND_BINARY`, and a
file named `payload.bin` whose bytes start with the PNG signature is
`ARTIFACT_KIND_IMAGE`.

- **The image allow-list is four raster signatures**, checked in
  `_sniff_image_mime` against the file's leading bytes only:
  `image/png` (`\x89PNG\r\n\x1a\n`), `image/jpeg` (`\xff\xd8\xff`), `image/gif`
  (`GIF87a`/`GIF89a`) and `image/webp` (a `RIFF`/`WEBP` container) —
  `state.ARTIFACT_IMAGE_MIME_TYPES`, the same tuple the raw byte route below
  draws its `Content-Type` from, so a fifth format cannot be added in one
  place and forgotten in the other.
- **SVG is deliberately excluded**, even though it is an image in the everyday
  sense: it has no raster magic-byte signature (it is XML text), and rendering
  agent-authored SVG inline — an `<img>` or `<object>` whose `src` is a run's
  own artifact — can execute an embedded `<script>` or event handler against
  the hub's own origin: stored XSS wearing a picture's extension, not a
  preview. A file that sniffs as SVG answers `_TEXT` (it decodes as text) or
  `_BINARY`, never `_IMAGE`, and stays behind the same `pull`/print path every
  other non-image file takes.
- **A previewable image is still capped at `state.ARTIFACT_INLINE_MAX_BYTES`
  (5 MiB)** before the raw byte route (`GET
  /api/runs/<id>/artifacts-raw/<path>`, task 023) will stream its bytes — an
  operator's browser has no business rendering an arbitrarily large file
  inline, and a job could otherwise make the hub's own response huge just by
  writing a big enough PNG. Over the cap, the route answers exactly like a
  non-image kind: `200` with today's `pull` wording (`state.ARTIFACT_BINARY`,
  "binary file -- copy it out with `ralphctl artifacts <run> pull`") as plain
  text, not bytes.
- **The raw byte route resolves a name through `state.artifact_relpath` only**
  — the one resolver the JSON artifact routes already use, so traversal and an
  absolute path are refused there and nowhere else needs its own check — and
  answers a `Content-Type` drawn **only** from `state.ARTIFACT_IMAGE_MIME_TYPES`,
  never `mimetypes.guess_type` (which would fall back to guessing from the
  URL's extension, exactly the thing this whole mechanism refuses to do).
  Every response, including a refused one, carries `X-Content-Type-Options:
  nosniff`.

`ralphctl artifacts ls`/`show` and the hub read the identical `kind` off the
same `artifact_entries()`/`artifact_entry()` dicts — one entry-for-entry
agreement, not two independent renderings that could drift.

### 12.2 Reflection

Reflection is the post-job post-mortem: opt-in (`reflect: true` in the job
config, `ralphctl start --reflect`), one extra iteration, run strictly *after*
the loop has reached a terminal state.

- **Exactly one iteration, outside the budget gate.** `run_job()` calls
  `_run_reflection()` once after `_run_job_core()` returns; it is not subject to
  `budget_left()`, so a job that exhausted its iteration budget still gets its
  post-mortem. The phase name is `reflect`, its prompt is the builtin
  `src/ralphd/prompts/reflect.md`, and its model is resolved by the job's model
  strategy like any other phase.
- **What it produces.** `artifacts/reflection/report.md` — what worked, what
  didn't, and concrete suggestions for the loop's own material — plus, when it
  has a specific textual change to propose, a `suggestions.diff` beside it: a
  unified diff against the prompt or skill files. **The diff is a proposal,
  never applied by the loop.** The prompt says so, and the value of the phase
  depends on it: a loop that edits its own prompts mid-flight makes every later
  iteration unreproducible. Applying it is an operator's act on a host checkout,
  through `ralphctl suggestions <id> apply --yes` (§10.1), and it is the *next*
  `start` that runs the result — the content hash moved, so a new image is
  built.
- **What it may touch.** The prompt's hard constraint is `artifacts/reflection/`
  and nothing else: not the workspace, not `tasks.json`, `status.json`,
  `notes.md`, `review-findings.md`, steering files, nor anything under
  `iterations/`. That is instructed, not sandboxed — reflect has the same tool
  access as every other phase. The engine-level guarantee is narrower and
  absolute: the job's outcome — `verdict`, `reason`, and the terminal state
  it is going to reach — is **settled** before reflect starts and is never
  touched by it, whatever `state` says on disk in the meantime (below), and
  `phase` resets to `None` when it finishes, so a terminal run never looks
  mid-phase.

**The `finishing` state (task 012, #56) covers the reflect window itself.**
Until this task, `_run_job_core()` wrote the real terminal `state` (and
`endedAt`) the instant the outcome was decided — *before* the reflect
iteration ran — so every surface gated on `state`/`TERMINAL_STATES` (`rm`,
the hub's delete button, `ralphctl status`'s `ended:` line, a follower
reading `events.jsonl`) treated a run that was still doing agent work as
finished and safe to act on. With `reflect: true`, `LoopSupervisor._finish()`
now writes the non-terminal `finishing` state instead — a member of
`NONTERMINAL_STATES` (§5.2), so every zombie/liveness check still treats an
engine that dies in this window as owning the run, exactly like `running` —
plus `verdict` (the settled value; it does not wait for `state` to go
terminal) and `pendingTerminalState` (the value `state` is going to become).
`run_job()` calls `_promote_finishing_state()` once `_run_reflection()`
returns (whether reflect ran, failed, or was skipped outright because a
signal was already taking the engine down), which writes the real terminal
`state` from `self._pending_terminal` — the exact values `_finish()`
decided, never re-derived. With `reflect: false`, `_finish()` writes the
terminal state directly, exactly as before this task, and `finishing` never
appears at all.

A process that **resumes** a run dir already recorded `finishing` (the
engine died mid-reflect — a crash, a `docker stop`, a host reboot) has
nothing left to decide: `run_job()` checks `state == "finishing"` before
doing anything else and, if so, promotes straight from the recorded
`pendingTerminalState`/`verdict` without re-entering the job loop, without
re-running planning/worker/review, and without re-attempting reflect —
redoing any of them would let a dead process's stale opinion overrule one
that was already settled and written down. `ralphctl repair --set-state
<state>` reaches the identical outcome by hand, with no engine started at
all, since `pendingTerminalState` is sitting right there in status.json for
an operator or script to read.
- **It retries on an infra-shaped ending.** `reflect` is in
  `INFRA_RETRY_PHASES`, so a dead endpoint during the post-mortem is retried like
  any other phase, with two adjustments that follow from the job being over. Its
  outage budget is capped at `REFLECT_OUTAGE_BUDGET_S` (300s, rather than the
  job's `infra_outage_budget_s`), because nothing is waiting on it; and when the
  job itself ended on an infra-shaped failure, reflect waits one backoff step
  (`reflect_infra_delay`) *before* its first attempt instead of firing into the
  same dead gateway in the same second. An operator abort gets no countdown and
  keeps its veto — the retry window parks the abort reason and the episode clock
  for its duration and restores them afterwards, so a reflect attempt can never
  rewrite the reason the job terminated with.

**A reflect failure is recorded, never swallowed.** From the outside, "reflect ran
and produced nothing" and "`reflect` was never enabled" look identical — an empty
`artifacts/reflection/` and a terminal run. So the engine leaves an explicit
verdict either way: `status.json` gains `reflect: {ok, error, endedAt}`, plus
`errorClass` on a failure (`null` while reflect is disabled or has not ended); a
`reflect_done` event carries `ok` and, on failure, `error`/`errorClass`; and on
failure `artifacts/reflection/FAILED.md` names the error, the fault class, the
timestamp, the run id and the job's own terminal state, and points at the last
`reflect` iteration's transcript and the `infra_wait`/`infra_retry` events
already spent on it.

**Two failure spellings, never one (task 014, #87).** #87's own incident — the
deadline fired mid-run, the reflect iteration returned no parseable contract
payload, and that window's `state`/`verdict` still came out `failed`/`unverified`
for a run whose work had actually held up — is a **degraded** reflection: the
iteration ran to a clean exit and left an untrustworthy or missing deliverable
(no `report.md`, an invalid/unparseable contract, or a contract that itself
disclaims `report_written`). `_reflect_failure()` (`loop.py`) returns
`REFLECT_FAULT_DEGRADED` for exactly that shape. Everything else — the iteration
never ran to completion, was interrupted, timed out, carried an in-band error, or
exited nonzero — is **fatal**, `REFLECT_FAULT_FATAL`: the iteration itself never
produced a trustworthy attempt at all. The two are never spelled the same way,
and neither one is wired to change the job's outcome: this task's decision is
that NO reflect failure, of either class, can fail a run — `_finish()` already
settled `state`/`verdict`/`reason` into `self._pending_terminal` strictly before
`_run_reflection()` is ever called, and `_promote_finishing_state()` promotes
only that recorded value, never anything reflect wrote. `REFLECT_FAULT_FATAL`
exists so a future change that decides a reflect failure SHOULD be able to fail
a run has a name to key off of that could never be confused with
`REFLECT_FAULT_DEGRADED`, which every existing `status.json`/CLI/hub consumer
already reads as "the job is unaffected".

The failure test is deliberately *not* `classify_fault()` — whose fault it was is
a question the retry wrapper already answered. The question here is only whether
the operator ended up with a post-mortem, so anything short of a readable report
counts: an iteration that never ran to completion, an interruption, a timeout or
tripped no-traffic watchdog, any non-empty error text (recorded verbatim), a
non-zero exit (`the reflect agent exited <code>`), and — the case that makes the
rule worth having — **a clean exit that wrote no `report.md`**, recorded as `the
reflect iteration wrote no artifacts/reflection/report.md`. The missing promise
line is the one thing that is *not* a failure: the report on disk is the
deliverable, not the sentinel.

A failed reflection never changes `state`, `verdict` or `reason`; the job is over. The one thing that does is a spent spend cap (§4.5): reflection is a capped hat like the others, so a refused or interrupted reflection under `spend_caps` holds the run `exhausted` or replans it, instead of promoting the settled outcome. A refused or interrupted reflection is recorded `ok: null` with no `FAILED.md` (§8.4); only an attempt that failed on its own is `ok: false`.
That is exactly why it needs its own surface, and it has one: `ralphctl status`
prints a wrapped `reflection: failed (<error>)` line — and nothing at all for a
successful or absent reflection — and the hub's run-detail card renders the same
wording as a warning, not an error.

**The tombstone is an assertion, so it only exists while it is true.** A run dir
outlives the attempt that wrote `FAILED.md`: a run whose reflection failed, was
resumed and reflected successfully the second time would otherwise end
`succeeded / verified` with a file beside its report claiming the post-mortem
never happened — and `terminal state: aborted (verdict unverified)` frozen from
the earlier episode. So a *successful* attempt deletes it
(`_clear_reflect_tombstone()`, one `reflect_tombstone_cleared` event, best
effort — a read-only artifacts dir must not turn a good post-mortem into a
crash). Deleting the file is also what retires the `reflect-failed` alias:
`ralphctl artifacts <run> ls` derives its rows from the files on disk
(`ARTIFACT_ALIASES`, §12.1), so there is no second piece of alias state to keep
in sync, and `artifacts show reflect-failed` goes back to exiting non-zero.
Only success falsifies a tombstone: the no-verdict path (§8.4, a signal taking
the engine down) neither writes nor removes one.

### 12.3 Reports

`artifacts/reports/` is a convention, not a mechanism: a PRD may ask for a
report and the agent writes it under the workspace's `artifacts/reports/`.
Apart from a `*-petitions.md` file there, which review reads from disk as
petition context ([docs/petition-format.md](docs/petition-format.md)), the
engine never reads a report, and no test in this repository checks one. What a run must deliver is working code proven by tests the CI
collects and a spec that does not contradict it; a report is at most a
pointer to that evidence. This repository ignores `/artifacts/` at its root,
so no run record, log or report is tracked here.

Screenshots follow the same rule from the other direction: the browser tier
writes its frames into the job's own artifacts dir (`RALPHD_ARTIFACTS_DIR`,
defaulting to `/run/ralphd/artifacts`), so the evidence for a UI change is
produced by the test that verifies it, not assembled afterwards by hand.

### 12.3a Notifications of a parked run

A run parked in `awaiting_input` (§4.5) sends three messages to the configured
`notifier_url`, each from the engine and each recorded as `notification.sent`
(or `notification.failed`) like any other notification:

1. **The park message**, exactly one, when the run parks. It carries the run
   id, the judge, the trigger, each blocking finding's clause with a one-line
   summary (its severity and curability: the posted text never carries the
   finding's evidence, which stays in the `operator_escalation` event and the
   hub), `expiresAt` (`never` when the timeout is `0`), the timeout outcome
   (`cure_now`, `next_approach` or `exhausted_approaches`) and the exact
   `ralphctl answer` command lines.
2. **The reminder**, exactly one, 10 minutes before `expiresAt`, or at half the
   input timeout when the timeout is under 20 minutes. It is recorded as
   `reminderSentAt` on `inputQuestion` before it is sent, so a restarted engine
   never repeats it. A park that never expires (timeout `0`, a `secret` park)
   has none.
3. **The timeout message**, when the timeout fires on a parked run, naming the
   outcome the engine took (§4.5). A run with `operator_input_needed_pause:
   false` never parks, so it sends none of the three.

A notifier that raises or answers a failure, and a run with no notifier
configured, never hold or fail the run: the park still parks, the timeout still
fires at `expiresAt`, and the failure is only a `notification.failed` event.

The two v0.38 parks that carry no findings, the petition hold and the
unchanged-review park (§4.6), send a different, smaller set: exactly ONE
best-effort message when the run parks (`run <run> is parked in awaiting_input`
plus the question's `text`, which names `ralphctl amend <run> ...` and then
`ralphctl answer <run>`), made with a single POST attempt (`max_attempts=1`), no
backoff and no retry. They are not on the retried operator-escalation path of
§4.6 (three attempts, `notification.escalation_undelivered` when all fail): they
emit no `operator_escalation` event, a failed attempt is only a
`notification.failed` event and never `notification.escalation_undelivered`, and
neither park ever expires, so neither has a reminder or a timeout message.

### 12.4 Completion hooks

`on_complete_cmd` is the notification hook, and it is deliberately the only one:
one shell command, run once, with the outcome in its environment. Everything
else — Telegram, Slack, a webhook, `mail`, a systemd unit trigger — is that
command's business, so ralphd ships no channel abstraction, no template language
and no retry queue. Set it with `ralphctl start --on-complete-cmd '<cmd>'` or as
a `job.yaml` field (so a template can supply it); unset is the default and runs
nothing.

- **When.** Once, in `ralphd-engine`'s `amain()`, immediately after
  `loop.run_job()` returns — strictly after the terminal state *and* after the
  reflect iteration when `reflect: true`, since both share that one point. It
  runs before the `on_complete: idle` wait, so an idling debug container has
  already fired its hook.
- **Where.** In the job container, via `asyncio.create_subprocess_shell`, as the
  non-root `agent` user. Not on the host.
- **What it receives.** The engine process's own environment plus
  `RALPHD_RUN_ID` (the configured run id), `RALPHD_STATE` (`succeeded`, `failed`
  or `aborted`) and `RALPHD_VERDICT` (`status.json`'s `verdict` —
  `verified`/`unverified` — or `""` when absent).
- **It cannot change the outcome.** A non-zero exit, or a failure to spawn at
  all, is recorded as an `events.jsonl` `log` event at `level: error` with a
  500-byte tail of stderr/stdout, and otherwise ignored — never the job's
  `state`, `verdict` or the engine's own exit code. Success is logged as
  `on_complete_cmd finished (rc=0)`.

**The security caveat is the environment, not the shell.** The hook inherits the
engine's environment, which is where forwarded LLM credentials live, and it runs
inside the container with the job's docker socket (given `--allow-docker`) and
its credential files at `~/.creds`. A hook that posts
`"$AWS_BEARER_TOKEN_BEDROCK"` to a webhook exfiltrates it, and the redaction of
§13.1 does not help: redaction scrubs what the *engine* persists and serves, not
what a hook sends over the network. Treat `on_complete_cmd` as code running with
the job's full privilege, and keep secrets out of its argument list for the same
reason the credential rules keep them out of tool-call arguments — the command
string is stored in the job config and echoed in the engine log.

---

## 13. Security

Four separate boundaries, each with a different failure mode: what happens to
secrets, what the docker socket grants, who can reach the API, and how much
latitude the agent has inside its own container.

### 13.1 Secrets

**The convention is env files, never flags.** `ralphctl start --creds <dir>`
points at a directory of `<name>.env` files; the CLI stages them into the job's
config dir (`~/.ralphd/configs/<run-id>/creds/`, the dir itself `0700`), which is
mounted read-only at `/config`; and the *engine* — not a shell script, not the
CLI — places them at container startup:

| placed at | mode | note |
| --- | --- | --- |
| `~/.creds/<name>.env` | `0600` | rebuilt in full on every placement, so a `DELETE` really removes the file |
| `~/.gitconfig` | default | copied verbatim |
| `~/.git-credentials` | `0600` | also runs `git config --global credential.helper store` |
| `~/.netrc` | `0600` | |
| `~/.ssh/` | `0700` dirs, `0600` files | recursive copy of `creds/ssh/` |
| — | — | an executable `creds/setup.sh` is run once with `HOME` set, for anything the above cannot express |

Placement happens in `engine/creds.py`, inside the one process that already
promises never to leak values, and it logs credential *names* only.
**`place_creds()`, like `place_skills()` and `check_hat_routes()`/`provider_keys()`
(#83 class), takes `home` as a required keyword-only argument with no ambient
`$HOME` fallback** — a caller that omits it gets a loud `TypeError` before any
filesystem write, never a silent rebuild of the real ambient `$HOME`'s cred
files; every production call site (`engine/main.py`'s startup, `engine/api.py`'s
creds/llm `PUT`/`DELETE` handlers) already has `skills.ambient_home()` on hand
and passes it explicitly. The mid-run LLM path's `apply_llm()` takes the same
required `home`. The handful of ambient-`$HOME` reads that genuinely are
correct as ambient — the CLI's own host-operator trust boundary, `skills.
ambient_home()`'s own sanctioned entry point, and a few more — are enumerated
with a one-line reason each in `src/ralphd/ambient_home_allowlist.py`, and
`tests/unit/test_ambient_home_allowlist_guard.py` fails the suite the moment a new,
unlisted ambient read appears or a listed one goes stale. The inventory
reaches the agent the same way: every phase prompt gets a
`## Credentials` section listing `~/.creds/<name>.env` file names with values
withheld, plus the sourcing rule (`set -a; . ~/.creds/<name>.env; set +a`).
Nothing is auto-exported into the agent's environment. Runtime CRUD
(`PUT`/`DELETE /config/creds/{name}`) writes into the writable overlay, not
`/config`, and the next iteration's prompt reflects it.

**Redaction is mechanical, because guidance is not enough.** The prompt rule
("never print, `cat`, `echo` or otherwise dump a credential file's contents, and
never paste a secret value into a command's arguments") is necessary and
insufficient — an agent reads a credential file to use it, and reads a
*container's environment* through `docker inspect` to debug it. So
`engine/redact.py` also enforces the rule the way Jenkins credential masking
does: the engine already knows every secret value it forwards or places, so it
scrubs those values out of everything it persists or serves.

The redaction set is a `value → label` map built from the process environment and
any `PUT /config/llm` env override — filtered to names matching
`TOKEN|KEY|SECRET|PASSWORD` (case-insensitive) or listed in
`KNOWN_LLM_ENV_NAMES` (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`,
`GOOGLE_API_KEY`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`,
`AWS_SESSION_TOKEN`, `AWS_BEARER_TOKEN_BEDROCK`) — plus a best-effort `KEY=value`
parse of `~/.creds/*.env` (quotes and a leading `export` stripped, unparseable
lines skipped), `~/.git-credentials` (the password inside the URL) and `~/.netrc`
(`password` fields). It is rebuilt at engine startup after credential placement,
and again after any `PUT`/`DELETE /config/creds/{name}` or `PUT /config/llm`.

Three independent scrub points then apply `scrub_text()`, longest value first so
one secret that is a substring of another is never left half-exposed, replacing
each hit with `[REDACTED:<label>]` (`env:AWS_BEARER_TOKEN_BEDROCK`,
`probe.env:TOKEN`, `git-credentials`, `netrc`). A hit is any spelling of the
value, not only the verbatim one, because the scrubbed text is mostly serialized
JSON (`mask_values`): every spelling `json.dumps` gives the value when it is
escaped any number of times, with `ensure_ascii` off or on at each level
(`secret_spellings`, bounded by the length of the text), is replaced in place,
and every run of JSON string-body text that holds a valid escape (the body of a
quoted literal, or a bare body with no quotes round it, in a JSON line or in
prose) is decoded as a string body and masked recursively, then re-encoded only
when it changed. A value nested as a document inside a string inside a
document, at any depth, written with escapes `json.dumps` never produces
(`\u0022`, every character as `\uXXXX`, upper-case hex, `\/`, surrogate pairs),
or echoed as a bare escaped body, is masked, and the scrubbed line stays valid
JSON:

1. `runner.py` — every line of a `pi` subprocess's stdout, before it is appended
   to that iteration's `output.jsonl`;
2. `state.py` — every event, as its serialised JSON text, before it is appended
   to `events.jsonl`;
3. `api.py` — `GET /logs`, in both tail and follow mode, at serve time, which
   retroactively catches a value only *recognised* as a secret after the line
   was written (a credential added mid-run).

**Honest limits.** Redaction is a value-substring filter over known values, and
that is all it is:

| limit | why it is accepted |
| --- | --- |
| only values `>= MIN_SECRET_LEN` (8) chars | a shorter floor mangles region codes and single words; corrupting ordinary transcript text is worse than the narrow gap |
| only values the engine knows | a token the agent mints itself mid-run (an OAuth exchange, a `curl` response) is not in the set and is not scrubbed |
| exact substring match | a value the agent transforms — base64, split across lines, URL-encoded — passes through |
| the map is never persisted | it is exactly as sensitive as the secrets in it, so writing it into the run dir to enable a second pass would put every secret on disk in plaintext next to the transcript it protects |
| host-side on-disk readers get write-time scrubbing only | `log_merge` takes its `scrub` callback as an injected argument; host-side callers pass nothing rather than pretending. A dead run's snapshot is exactly as scrubbed as the file, and misses only scrub point 3's retroactive catch |

**Never in an image, never in a commit.** No credential is baked into the
container image: the image ships the engine, `pi`, a docker client and a browser,
and receives everything job-specific through the read-only `/config` mount.
Nothing under `~/.ralphd/` belongs in version control, and the review phase
independently checks the workspace for "secrets in committed files".

**What stays your responsibility.** Three things the engine cannot do for you:

- **Secrets at rest on the host are plaintext `0600` files.** The config dir is
  `0700` and holds `llm-wiring.json` (the resolved `--llm` env, so `resume`
  reproduces the wiring from a different shell), `env-wiring.json` (the ordered
  `--forward-env`/`--llm-env`/`--env` pairs), `pi/models.json` (a resolved
  `apiKey`) and the staged `creds/` copies; the run dir's `.api-token` is `0600`.
  That is filesystem permissions, not encryption, and there is no keyring
  integration. `ralphctl repair --env KEY=VAL` edits the persisted wiring in
  place without echoing a value — its audit event records key names only.
- **Scope the credential, not the prompt.** The API bearer token is equivalent to
  the job's credentials, and the creds API is full CRUD including read-back. A
  job gets whatever the credential it was handed can do; hand it a scoped one.
- **Read a transcript before publishing it.** Transcripts are verbatim tool
  arguments and output, scrubbed for known values — a bound, not a guarantee.

### 13.2 Docker access

`ralphctl start --allow-docker` mounts the host docker socket (default
`/var/run/docker.sock`, overridable via `RALPHD_DOCKER_SOCK`) and adds its group
with `--group-add <gid>`, computed at launch because the gid differs per host.
Containers the job starts are **siblings** on the host daemon, not children.

**This is root on the host, stated plainly.** A job holding the socket can
`docker run --privileged -v /:/host …` and own the machine; the non-root `agent`
user, the read-only `/config` mount and every other bit of container hardening
are irrelevant the moment the socket is there. There is no partial-trust variant,
because a socket proxy that permits `run` at all permits arbitrary mounts — so
the CLI prints a loud warning at launch and the guidance is the honest one: use
it only with PRDs you trust as much as your own shell. Without the flag there is
no socket, which is the default.

**Docker access is a property of the run (#297).** `start` records it, on or
off, in `<config-dir>/docker-access.json` (`{allow_docker, setBy, at}`), and
every later container for the run re-applies it: a bare `resume`, a `doctor
--fix` auto-resume, the abort → edit → resume recipe. Precedence on `resume` is
explicit flag (`--allow-docker` / `--no-allow-docker`, mutually exclusive, and
re-recorded with `setBy: resume` once `docker run` succeeds) > record > off,
so a run with no record (started before 0.32.2) and a run started without the
flag never gain the socket by themselves. Each re-application re-validates the
socket and re-prints the warning; a recorded grant whose socket is missing or
not a socket is refused with exit `2` before the resume mutates anything,
never silently dropped, and so is a record that exists but cannot be read
(it may have been a grant; an explicit flag decides and rewrites it). `start`
and a flagged resume write the record atomically. The record lives in the config dir (mounted
`/config:ro`), not in the run dir's `host.json` next to `network`: the run dir
is writable from inside the container, and a grant the agent could write would
be a root escalation on the next unattended resume. `ralphctl status` and the
hub show it as `dockerAccess` / a `docker:` line (§5.2).

Since the escalation is all-or-nothing, the mitigations are about the job not
destroying *itself*:

| mitigation | mechanism |
| --- | --- |
| the job container is identifiable | always labelled `ralphd.run=<run-id>` **and** `ralphd.role=job`, with or without `--allow-docker` |
| siblings are identifiable | prompts instruct labelling every sibling `ralphd.run=<run-id>` plus `ralphd.role=sibling`, and preferring `--rm` |
| the job knows its own id | `RALPHD_SELF_CONTAINER_ID` carries the `ralphd-<run-id>` name the CLI chose — known before `docker run` returns, and accepted anywhere docker accepts an id |
| cleanup cannot self-destruct | the documented idiom is two-filter, always: `docker ps -aq --filter label=ralphd.run=$RALPHD_RUN_ID --filter label=ralphd.role=sibling` |

**Never clean up by the run label alone.** The one-filter form matches the job
container too, so `docker rm -f` over it kills the run mid-iteration, loses that
iteration's work and transcript, and leaves the run dir non-terminal. That is why
the two-filter form appears in every copy of the idiom — phase prompt, example
skill, architecture doc, CLI doc — and why three tests keep it that way (§14.3).
In-container cleanup is optional anyway: end-of-run reaping is the CLI's job, and
`ralphctl stop`/`rm` reap by run label alone, host-side and deliberately, because
there the job container *should* go too. Labelled images and volumes survive both
and are your cleanup.

### 13.3 API exposure

The engine's HTTP API is the job's whole control surface, and its exposure is two
independent settings.

**`--api-token` is a network control (who on the network may call the API at
all) and was never a container boundary (task 005/#62, requirement A).** It
predates and is orthogonal to the *container* boundary below — a second,
independent gate that closes the hole `--api-token` never covered: an
iteration running inside the same container and network namespace as the
engine's own control plane, over the same loopback port an operator's
`ralphctl` also reaches. `ralphctl start`/`resume` provision a
`JobConfig.control_token` **unconditionally**, whether or not the operator
ever passes `--api-token`, and it gates only the mutating half of the API
(`POST /steering`, `/rule`, `/answer`, `/interrupt`, `/pause`, `/resume`, `/retry`, `/abort`,
`/shutdown`, `PATCH /config/budget`, every `PUT`/`DELETE` under `/config`),
checked against `X-Ralphd-Control-Token`, a header distinct from `--api-token`'s
`Authorization: Bearer`. `PiRunner` strips `RALPHD_CONTROL_TOKEN` (and
`RALPHD_PORT`/`RALPHD_API_TOKEN`/`RALPHD_BIND`) from a spawned iteration's own
environment (task 003), so an iteration's own HTTP client can never present
it — asserted per mutating route in `tests/component/engine/test_control_plane_auth.py`. See
`docs/api.md`'s "container boundary" section for the full route inventory and
the fact-5 measurement this closes. This is not a sandbox claim (fact 17): a
container with its own docker socket mounted can still reach the control plane
some other way; what this closes is the one demonstrated, cheap route.

- **Default: loopback, no auth.** The container's port 7777 is published as
  `-p 127.0.0.1:<port>:7777`. Nothing off the host can reach it, so nothing more
  is required to make that true.
- **Token.** `--api-token <t>` (or `auto`, which generates
  `secrets.token_urlsafe(24)`) makes a middleware require `Authorization: Bearer
  <t>` on every route except `/healthz`, answering `401` with `{"title":
  "unauthorized", "status": 401}` otherwise. The CLI writes the token to the run
  dir's `.api-token` (`0600`) and sends it on every call; the hub proxy reads the
  same file per run.
- **Bind.** `--api-bind` (default `127.0.0.1`) is the host-side address of the
  publish rule. With `--network host` there is no publish rule at all — docker
  ignores `-p` in the host network namespace — so the CLI injects `RALPHD_PORT`
  and `RALPHD_BIND` instead and the engine binds that address itself. (Absent
  `RALPHD_BIND` the engine binds `0.0.0.0` *inside* the container, which is
  correct precisely because docker's publish rule is the boundary in that mode.)

**Off loopback, the token is the only boundary.** Two things change at once when
`--api-bind` is not `127.0.0.1`, or when `--network host` removes the
docker-level isolation layer: everything the job can do — read its credentials
back through the creds API, steer it, abort it, hot-swap its skills — becomes
available to whoever can reach the port, so `--api-token` stops being optional;
and no second layer is left to save a misconfigured bind. `ralphctl doctor`
therefore flags a `host`-network job explicitly, noting that the API binds
`--api-bind` directly with no docker port-publish isolation, so auditing a run's
exposure does not mean reconstructing that.

The hub is separate and simpler: `ralphctl ui --bind` defaults to `127.0.0.1` and
the hub has **no authentication of its own**. It reads the registry directly and
proxies live container APIs using each run's stored token, so binding it off
loopback publishes every run's control surface to whoever can reach that port. It
is a local tool; keep it local.

#### Content-Security-Policy (task 024, issue #54)

Every hub response — the static bundle, every JSON route under `/api/`, and the
raw artifact byte route (§12.1) — carries the same `Content-Security-Policy`
header, `ui_server.HUB_CSP`, sent from the two shared response helpers
(`_send_json`/`_send_bytes`) so no route can forget it:

```
default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self';
connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'
```

No `'unsafe-inline'`/`'unsafe-eval'` anywhere — the static bundle has no inline
`<script>`, no `onclick="..."` attribute and no inline `style="..."` attribute
or `<style>` block, so the tight policy costs the hub nothing. The point is the
same one `X-Content-Type-Options: nosniff` serves on the raw artifact route: a
file an agent inside the job container wrote — an artifact, a note, a PRD, a
reflection report — is served back to a browser at the operator's own origin,
and this is the barrier that stops one of those files turning into script that
acts against that origin. It applies to the hub only; the engine's own HTTP API
(§9) is a JSON control surface with no HTML rendering and carries no such
header.

### 13.4 What the agent is allowed to do

Inside its container, essentially everything. That is the design, not an
oversight: a loop that has to ask permission cannot run for twenty hours
unattended, and the container plus a scoped credential is the boundary that makes
broad latitude affordable. The agent runs as non-root `agent`, owns `/workspace`
completely, has normal outbound network, and — with `--allow-docker` — the socket
of §13.2. **The one thing it may not do is end its own run** (v0.7, §13.4's uid
boundary below).

**Prohibitions belong in the PRD.** The review phase reads the PRD as the contract
and verifies it requirement by requirement, so a constraint written there is
independently checked by a phase told to trust nothing the worker claims — and
that phase also checks the workspace for damage, debris and secrets in committed
files. A constraint written only into a phase prompt gets no such check.

**Prompt rules are not a security boundary; engine-level self-protection is.**
The distinction is load-bearing rather than theoretical: an instruction not to
dump credentials is why redaction is also mechanical (§13.1), and an instruction
not to kill the run's own container is why the safe cleanup idiom is *expressible*
at all (§13.2). Where an invariant matters, the engine defends it in code:

- **`ralphd-engine --help` and `--version` are argument-parsed up front** and exit
  `0` before `amain()` runs: no config load, no directory creation, no server, no
  port bound, no lock taken. A bare `ralphd-engine --help` inside a live job's
  container is therefore harmless — which matters, because an agent exploring its
  own environment types exactly that.
- **The run dir takes an exclusive, non-blocking `flock`.** A second engine
  pointed at the same `RALPHD_RUN_DIR` prints a diagnostic naming the run dir and
  exits `3` (`EXIT_RUN_DIR_LOCKED`) without touching any other state file; the
  holder keeps serving, unaffected. Because `flock` is kernel-held and
  process-lifetime it is released on any exit including `SIGKILL`, so a killed
  engine never leaves a stale lock that blocks recovery.

What the engine deliberately does *not* protect against is an agent signalling
other processes inside its own container: a `SIGKILL`/`SIGTERM` reaches the
running `pi` subprocess (its own iteration) directly, because they share one PID
namespace. What it *does* protect — since v0.7 — is itself.

**The uid boundary: an iteration cannot signal its supervisor (#48).** The engine
is PID 1 with the argv `ralphd-engine`, and the image used to end in `USER agent`,
the same uid iterations run as, so `pkill -f ralphd-engine` from inside a task was
both a match and permitted — it ended a 9h36m run. `container/Dockerfile` now sets
**no `USER`**: the entrypoint and the engine start as root, and
`engine/privsep.py:separate_engine_identity()` runs `setresgid(0, agent_gid, 0)`
and `setresuid(0, agent_uid, 0)` before anything else in the process — before the
first file is written, before the API listens.

- **Real and saved uid stay `0`**, and `kill(2)` permission is decided by exactly
  those two, so no process running as `agent` can signal the engine: not by pid,
  not by process group, not by any `pkill`/`killall` pattern (`ptrace` follows the
  same rule). The attempt is `EPERM`; the iteration carries on as an ordinary
  iteration and the run keeps going.
- **The effective uid stays the agent's**, and file ownership is decided by that,
  so every file the engine writes into the bind-mounted run dir, the workspace and
  `$HOME` is owned by uid 1000 exactly as before. This is why the cheap route was
  the right one: the `$HOME` config overlay (§5), the `~/.creds` files pi reads
  (§13.1), the git identity commits are made under, and the host user's ability to
  read and delete its own run dir are all unchanged. An engine holding a *third*
  uid would have had to give one of those up.
- **Each iteration is dropped all the way down**, `user=`/`group=` on the spawn
  (`privsep.agent_child_kwargs()`), which moves the child's saved uid too — no
  half-dropped iteration that could climb back. `on_complete_cmd`, being
  operator-supplied shell, runs under the same drop. Signals still flow *downward*:
  the engine's `interrupt()` can `killpg` its own iteration.
- **No boundary is claimed where there is none.** The engine also runs unprivileged
  — the whole test suite does, `docker run --user 1000` does, and a *derived* image
  (`--base`, §8) still ends in `USER 1000` — and then every privsep function is a
  no-op that logs one warning, leaving the pre-v0.7 arrangement rather than
  refusing to start. `privsep.separated()` reads the live process credentials, not a
  startup flag, so nothing can report a boundary the kernel is not enforcing.

**The task record is root-owned under the same boundary (task 105, #60
requirement D).** `RunDir.write_tasks()` — the sole authorized writer of
`tasks.json` (§3.5, task 013) — routes its atomic write through
`privsep.write_root_owned_json()`, which uses `privsep.root_for_write()` to
raise the engine's own *effective* uid back to `0` for exactly the duration of
that one write (`setresuid(0, 0, 0)` … write … `setresuid(0, agent_uid, 0)`,
restored in a `finally` so a write that raises never leaves the effective uid
at root) and then `chmod`s the file `0644`. Under the boundary `tasks.json`
ends up owned by root, readable by the agent uid but not writable by it —
**hand-editing a live run's task record from inside a job container is no
longer available**; `ralphctl steer` and `ralphctl amend --reopen` are the
channels an operator uses instead. (Task 004 later moved the authoritative
record itself out of the run dir, §5.1.1; the run dir's `tasks.json` is now
the read-only view, and a host edit of it is reported as
`plan.external_edit_refused` and overwritten on the next plan write.)
Every other file the engine writes stays owned by the agent uid exactly as
above; this is the one deliberate exception. Without the boundary
(`separated()` false) the write degrades to an ordinary agent-owned write with
one warning per process, the same discipline as every other privsep function —
never a second code path. Proved in a real container by
`tests/e2e/test_engine_uid_docker.py` (ownership, mode `0644`, and a `docker exec
--user 1000:1000` write attempt refused with `Permission denied`); the
degrade and the elevate/restore bracketing are covered at the fast-lane tier
by `tests/component/container/test_engine_uid_boundary.py`.

**Raised windows are serialised, and a lost record write is a resumable fault
(v0.41 requirements H.2-H.3).** The effective uid is one value for the whole
process (`setresuid` is broadcast to every thread), and the engine writes
records from `asyncio.to_thread` as well as from the loop, so
`privsep.root_for_write()` is a process-wide critical section: one re-entrant
lock plus a depth counter. Windows on different threads run one after another,
and a window nested on one thread restores the agent uid only at the outermost
exit, so no body ever runs with the uid dropped out from under it. The
separation check (`privsep.separated()`, which reads the live credentials and
so answers False while any window holds the raise) runs only once the lock is
held, and only for the outermost window: a second thread waits for the first
window's restore and then raises for itself, and a nested window yields
`elevated=True` without re-checking. Nothing
about who may be root changes: the raise still happens only inside the engine
process and the agent uid is restored the moment the last window closes. When
a write of the protected task record meets `PermissionError`,
`privsep.write_protected_tasks_json()` re-asserts the record directory's owner
and mode (root, `0700`) and retries the write once. A second failure raises
`privsep.RecordWriteFault` (a `BaseException`, so no `except Exception` on the
way up can carry on as if the plan had been saved), and `run_job()` ends the
run `aborted` with `faultClass: "record_write"` and a `reason` on
`status.json`, a `run.fault` event carrying the same `faultClass`, no reflect
iteration and no verdict on the work. The write may be a condition poll's
(`until.cmd`), beside another active hat or at the selection boundary: a
poll's recording or release that ends in the fault is raised (beside a hat, at
the end of that hat's iteration), never logged and carried on, and that
iteration is not recorded as a failed one. The fault outranks any other poll
failure: when several polls fail together it is the one raised, an ordinary
failure of a sibling poll (a one-off event-append `OSError`, say) is raised
only once no poll still running could end in the fault, and a fault still
queued when the job ends is raised then, whether the job core returns or
unwinds with an ordinary error (the fault outranks that error, which is logged
and never converted: an ordinary error with no fault queued ends the run as it
always did, and a cancel stays a cancel). The fault ending never depends on
reading the record the failed write left behind: when the record directory is
left unreadable, even unsearchable, the engine's own record read serves the
last good record (never `{}` and never the agent-readable view), and the
`status.json` write keeps the `planPhase` it already published if the record
cannot be read at all, so the run still ends `aborted` with
`faultClass: "record_write"` and one `run.fault`. It is an infrastructure fault:
`ralphctl resume` continues the same approach from the last record that landed.
Engine start re-asserts the record directory's owner and mode before anything
reads it, the run-directory location included when there is no record mount.
A re-assertion that is denied, or a record directory that cannot even be
inspected (its `stat` or `lstat` refused), ends the start the same way with or
without a mount: before any hat runs it ends `aborted` with `faultClass: "record_write"`
and one `run.fault`, exits non-zero without raising, and leaves the committed
record and the agent-readable view untouched: their bytes and the record's
owner and mode. What it leaves on the record's directory is set out in the two
cases below. Such a start hands back to the
agent uid only an empty record mount, never a directory that holds the record
(the run-directory location when there is no mount), so a later start whose
repair succeeds loads that record on the same approach.
A re-assertion of a record directory first reads that directory's owner, group
and mode, whichever directory it is: the record mount, the run-directory one
beside it while the authority still sits there (a start that finds a mount), or
the run-directory one when there is no mount. A record mount whose record cannot
even be looked at (its `stat` refused) is repaired in a privilege window of its
own, never nested inside the window that took the look; a failed repair of such
a mount ends the start too, whether or not the look then succeeds. Such a mount
is re-asserted twice in one start (repaired before its record is looked at
again, then re-asserted before the start goes on), and "original" always means
what the directory had when the start first re-asserted it, never the
root-owned 0700 a first repair left. What a failed re-assertion leaves on the
directory comes in exactly two cases.

(a) A refused chown or chmod, with privilege transitions working: when the
repair or the check after it fails (the chown landed and the chmod is denied,
the chmod landed and the verification `stat` is refused, or a mount's second
re-assertion is denied or cannot look at the directory after the first one
succeeded), the engine puts back the owner, group and mode the directory had
before the start, with or without a record mount, inside the same privilege
window and before the fault is raised. Putting it back is confirmed by reading
the directory back, and a chown, chmod or look refused while restoring does not
end the restore: it re-reads the directory and re-applies only what still
differs, for up to three passes. A refusal that clears within those passes (a
one-time `EAGAIN` or `EINTR`, for example) leaves the directory with its
pre-start owner, group and mode. A refusal that outlasts them (the filesystem
still denying the restoring chown or chmod on every pass) can leave a mix:
each field a pass did put back keeps its pre-start value, and each field still
refused keeps what the failed step left, for example a mount still root-owned
from its first repair with its pre-start mode back. The unconfirmed restore is
logged: the directory's metadata is not guaranteed then, beyond what the
read-back confirmed.

(b) A refused or interrupted privilege transition (`setresuid` or `setresgid`
failing with `EAGAIN`, or interrupted with `EINTR`) during a startup repair,
rollback or re-assertion window: the raise that opens a window, the drop back
to the agent uid that closes it, or either one at the windows that look for the
mounted record. The engine tries to put the saved owner, group and mode back
(under the raise a refused drop left in effect, or in a fresh privilege window
after a refused raise, up to three immediate attempts) and to re-apply the drop
(up to three immediate passes), but nothing about the directory or the uid is
guaranteed in this case: the directory's metadata may be left partly changed,
and the effective uid may be left at root instead of the agent uid (a drop
refused every time is logged and leaves it there). This corner is tracked as
GH #355.

In both cases the start ends the same way: before any supervisor or planner
starts, with exactly one resumable `record_write` fault (the run `aborted`,
one `run.fault`, never a bare error out of startup), both task copies (the
committed record and the agent-readable view) byte for byte as they were, and a
later start, once privilege is available, re-asserts the directory and resumes
the same approach. An empty mount is then handed back to the agent uid like any
blocked start's mount. The windows that read back a freshly migrated copy or
remove the superseded run-directory copy put back no directory metadata (the
mount already holds the committed record and keeps the repair): a mounted copy
that already committed before such a failure stays committed, and the
run-directory record it came from is kept unless it was already removed after
the mounted copy verified.
A directory that cannot be
inspected before the repair is not changed at all. The resumed episode starts without the
`faultClass` key. When a resume
moves a record that still lives in the run-directory location into an empty
record mount, startup repairs that directory first and then lifts the record
it holds; it seeds the mount from the agent-readable view only when the
authoritative record is known to be absent (its directory or file does not
exist). A record that exists but cannot be read, does not parse, or holds no
`tasks` list is not absent, so a failed repair leaves the mount unseeded and
the run-directory record in place rather than restoring a deferral the
committed record had already released. A repair that fails leaves the mount
unseeded and the agent-readable view unrefreshed even when the record behind
it can still be read (a directory that is searchable but not listable, for
example), and even when that directory holds no record file; a mount whose own record cannot be
ruled out is never overwritten. Each of these unseeded outcomes is a blocked
migration, and it ends the engine's startup before the API listens and before
any hat runs: exit status 1, the run `aborted` with
`faultClass: "record_write"` and one `run.fault`, the approach unchanged, no
planner started and no replacement plan written. The mount stays empty and the
run-directory record and the view are left byte for byte as they were, so a
`ralphctl resume` whose repair succeeds migrates the original record and
resumes the same approach. The run-directory location is removed only after
the mounted record is committed and verified: it must read back as exactly the
record it was copied from, or the run-directory record must be known to be
absent. A migrated copy that does not read back as written is withdrawn and
ends startup with the same fault, and a run-directory record that cannot be
read, or differs from the record already in the mount, is kept. Proved at the
component tier by `tests/component/container/test_privsep_thread_race.py`
(real threads over a fake privilege layer),
`tests/component/container/test_privsep_record_write.py` and
`tests/component/engine/test_record_write_fault.py` and, for a condition poll
beside an active worker, `tests/component/engine/test_deferred_until_poller.py`.

**An operator ruling review must honour, unforgeable from inside (#26).**
Review trusts nothing the run itself produced — `tasks.json`, commit
messages, its own notes are all things a phase running inside the container
can write — so "let the operator write text review will read" cannot mean
another file under `/run/ralphd`; a prompt instruction not to touch it would
be policy, not a property, exactly the distinction this section already
draws. `ralphctl amend` (§10.4) instead writes, from the HOST process, into
`config_root(run_id)`, the SAME directory already bind-mounted `:ro` as
`/config` — the one thing `job.yaml`/`prd.md` already lean on for "the
operator configured this, the run didn't." The job container carries no
`--privileged`/`--cap-add` that could remount it writable, so a file placed
there after the container starts is something every phase (planning, worker,
review, verify, reflect) can read but provably cannot write. `engine.loop`'s
`_operator_amendment_review_context()` reads `CONFIG_DIR/amendments/`
directly at every review-phase prompt build — deliberately never through the
writable config overlay (§6.4), which lives inside the container's own
filesystem and is reachable by the worker's shell with no API needed, which
would reopen exactly the forgeability this channel exists to close — and
`review.md`'s "Operator rulings" section states the rule the reviewer follows:
treat every ruling found there as authoritative, because of where it lives,
never because of how it reads. A third ruling kind (v0.14, requirement E),
`mode: status`, travels the same channel but never reaches that review
context: it is applied to `tasks.json` by the engine itself at load time and
at every later worker/review step boundary
(`LoopSupervisor._apply_operator_status_rulings()` calling the single applier
`engine.state.apply_amendment_status_rulings()`, which validates the move
against `transitions.TASK_STATUS_TABLE`/`TASK_STATUS_VIGILANT_DELTA`, refuses
an illegal one, leaves `validationAttempts`/`tierLadderExhausted`/
`successCriteria` byte-identical, and emits `amendment_status_applied` with
`source: operator`).

**The operator answer channel (task 013, v0.23 requirement A.2, #224) is
deliberately NOT built on this unforgeability property.** `ralphctl rule
--file`/`POST /rule`/the hub textarea all need a write path reachable from
INSIDE the container (`POST /rule` is handled by the very process this
section is about, not by a host-side `ralphctl` process the way `amend`
is), so `rulings/` lives under the RUN root, bind-mounted read-write, not
under `config_root`. Its trust rests on a different property: there is
exactly ONE writer path to it (`RunDir.add_ruling`, reached identically by
the CLI, the API and the hub proxy), so a ruling the operator did not
submit can only appear there if something already holds control-plane
write access to this run — the same trust boundary `ralphctl steer`
already relies on, not a NEW one. `review.md`/`task-verify.md`'s "Operator
answer-channel ruling(s)" section is deliberately a different heading from
"Operator rulings" in the same prompt, precisely so neither hat conflates
the two channels' trust justifications.

What is left: the derived-image path above, and PID-namespace isolation per
iteration (§15), which would additionally let the engine tell "stop this one
iteration" from "the container is being torn down".

---

## 14. Testing

The suite has three layers, by directory (`docs/testing.md`): `tests/unit/` (pure, no process),
`tests/component/<area>/` (one area's behaviour, in process or with the process boundary stubbed)
and `tests/e2e/` (real processes, real docker, a real browser). The e2e layer drives the real
`ralphctl` and `ralphd-engine` executables and asserts through the HTTP API, the run dir's own
files and `docker` CLI introspection. One `conftest.py` holds the shared fixtures, and stub
programs are the reason the suite is affordable. No count of modules or tests is stated here: a
count is measured by collecting the suite (`TIER_CEILINGS`).

### 14.1 Tiers

`pyproject.toml` declares the lane markers `docker`, `browser` and `nightly` beside the layer
markers; below the lanes, the tiering is a matter of which stub a module reaches for.

| tier | how it runs | modules | what it proves | cost |
| --- | --- | --- | --- | --- |
| **Pure unit** | no subprocess at all | `test_fault_classifier.py`, `test_pricing_map.py`, `test_pricing_aws.py`, `test_log_merge.py`, `test_durations.py`, `test_fault_class_meta.py` | pure functions: the infra signature table, pricing arithmetic and the shipped rate table, transcript merging, duration formatting | milliseconds |
| **Live engine + stub `pi`** | a real `ralphd-engine` process launched directly, no docker, with `tests/stub-pi/pi` first on `PATH` | the engine, hub and judges modules that launch one | the whole loop, the API, retry/refund, reflection, steering, budgets, crash-and-resume — everything the engine does | seconds per module |
| **CLI + recording stub `docker`** | `RALPHD_DOCKER` points at `tests/stub-docker/docker`, which appends every argv to a log and fakes just enough daemon behaviour | the CLI and container modules that read its log | that `ralphctl` builds the right `docker run` — labels, mounts, `-e` wiring, ports, network mode — and that `resume` reproduces it | seconds |
| **Real docker siblings** (`-m docker`) | builds `container/Dockerfile` as a real image and drives the real daemon | `test_docker_sibling_e2e.py`, `test_sibling_cleanup_job_safe.py`, `test_cli_docker_integration.py`, `test_image_real_build.py` | the image actually works: creds land at `~/.creds`, skills are symlinked, the API is reachable, `stop` reaps, `resume` continues, `--no-detach` exits on the right verdict, the documented cleanup command spares the job container, and (`test_image_real_build.py`) the *generated* derived recipe really builds on a minimal base and really runs `ralphd-engine` | minutes; needs a socket |
| **Real browser** (`-m browser`) | shells out to `playwright-cli` (never imports it) driving real Chromium against a real `ralphctl ui` | `tests/e2e/test_browser_hub.py` and its siblings | the hub renders from real fixture and live run dirs, and its interactions have real effects — a submitted steering form creates a file under `steering/` | minutes; needs `playwright-cli` |
| **Doc and guidance consistency** | greps the tree, walks the real argparse tree (`cli.main.build_parser`) and renders real prompts | `tests/component/docs/conformance/` (`test_command_surface.py`, `test_name_claims.py`, `test_stop_states.py`), `test_prompt_lint.py`, `test_sibling_cleanup_guidance.py`, `test_toolchain_sibling_guidance.py` | the docs, prompts and example skills say what the code does — including that every documented flag, subcommand, route and response field exists | milliseconds |

The two heavyweight tiers **skip cleanly** rather than erroring when their
dependency is missing — no docker socket, no `playwright-cli` on `PATH` — so a
plain run on a bare machine is still green, and the skip is visible.

The `docker` tier carries two environment-specific accommodations that exist
because ralphd's own development happens *inside* a ralphd job container:
`tests/docker-hostpath-wrapper/docker` rewrites `-v` sources under `/workspace`
to their host equivalents before exec'ing the real binary (a no-op on a bare
host), and those tests pass `--api-bind <docker0-gateway>` so the published port
is reachable from a sibling container.

### 14.2 Determinism

**No test ever calls a real LLM.** `tests/stub-pi/pi` is a stub agent runtime: it
reads a phase prompt on stdin, emits `pi`-shaped NDJSON on stdout, and mutates
the run dir the way a real iteration would. Its behaviour is driven entirely by
`STUB_*` environment variables the test sets, which is what makes adversarial
scenarios reproducible instead of anecdotal — how many tasks the planner creates,
how many reviews reject before verifying, a worker that never changes
`tasks.json` (stagnation), a `message_end` carrying `stopReason: "error"` at
`exit_code: 0` (an in-band provider fault), a 1 MiB single line, one malformed
non-JSON line, a run of instant no-output exits (a broken credential), a sleep
between `tool_execution_start` and its matching end (a real observable window for
a liveness assertion), a deliberate echo of a planted secret into both assistant
text and a tool call's arguments.

**No real clocks, no real sleeps in the retry tests.** The backoff wait is an
interruptible `asyncio.Event` race in `_wait_out_backoff`, never a bare
`asyncio.sleep` — which is a product requirement (`POST /retry` must be able to
skip a countdown) and also the seam the tests replace. `_stub_attempts()` swaps
`_run_iteration_once` for a scripted result feeder and `_wait_out_backoff` for a
recorder returning `(seconds, False)` — "waited the whole backoff, woken by
nobody" — so a test asserts the exact wait sequence (`[0.1, 0.2, 0.4, 0.4, 0.4,
0.4]`) as data, and the thirty-minute endurance assertion rides out a *virtual*
outage against the shipped default schedule in milliseconds.

**No real containers where a recording will do.** The stub `docker` answers
`ps`/`inspect` from environment knobs and logs argv, so wiring assertions cost
nothing. Its `STUB_DOCKER_LIVE_ENGINE` knob goes one step further: `docker run`
launches a real engine via `live_engine_supervisor.py`, which `SIGKILL`s it the
instant `status.json` reaches a terminal state — deterministically reproducing
"the API dies exactly at job completion" instead of racing for it.

**No shared state.** Every fixture builds its own registry, config dir, run dir,
workspace and free TCP port under `tmp_path`, and stops every process it started
at teardown.

### 14.3 Invariants asserted by tests

Beyond behaviour coverage, a set of tests exist specifically to keep a
*structural* property true — the kind of property that decays silently and is
expensive to rediscover.

| invariant | guarded by |
| --- | --- |
| The auto-resume default lives in exactly one literal: `AUTO_RESUME_DEFAULT` in `src/ralphd/cli/main.py`. Every reader — the flag layering, the registry-config default, the pre-existing-run fallback, `doctor --fix` — goes through it, and the tests are parameterised over its value rather than spelling the boolean out, so flipping it is a one-line change that does not rewrite the suite. v0.7 flipped it (§8.8) and that is exactly what it cost: the one literal, the two tests that are *about* the default, and the fixtures that meant "an opted-out run" and now say `--no-auto-resume`. | `tests/component/cli/test_cli_auto_resume.py` (imports the constant and greps the source line) |
| There is exactly one log-merge implementation. Only `src/ralphd/log_merge.py` may synthesise a `ralphd.iteration` boundary out of a `meta.json`, and only a named allowlist of modules may read `output.jsonl` at all (`log_merge.py`, `engine/api.py`'s single-iteration raw route, `engine/loop.py` which writes it, `engine/redact.py`). | `tests/component/hub/test_log_merge.py::test_no_duplicate_merge_implementation`, plus `::test_api_and_on_disk_merge_are_identical` asserting the live and on-disk paths agree byte-for-byte |
| The documented sibling-cleanup command leaves the job container alive. The two-filter form is run for real against a real daemon and the job container must survive; the forbidden one-filter form is *also* run, and must really delete it, so the test fails if the danger it guards ever stops being real. | `tests/e2e/test_sibling_cleanup_job_safe.py` (`-m docker`): `::test_documented_cleanup_removes_siblings_and_spares_the_job`, `::test_the_forbidden_form_really_does_delete_the_job_container`, `::test_ralphctl_stop_and_rm_still_reap_everything` |
| No copy of the docs, prompts or example skills teaches the run-label-only form, and every rendered prompt carries the safe one. | `tests/component/docs/conformance/test_command_surface.py::test_the_documents_teach_the_sibling_only_cleanup_filter` (the `cleanup.*` clauses), `::test_a_drifted_cleanup_document_fails_naming_the_clause`, `::test_rendered_prompt_has_no_run_label_only_cleanup_command`; `tests/component/engine/test_sibling_cleanup_guidance.py` for the per-prompt and self-id cases |
| The infra signature table holds family by family, with negative cases. Each family — DNS, TCP connect/teardown, half-closed stream, TLS, the SDK's opaque `Connection error.`, gateway 5xx, back-pressure, Bedrock/capacity — is asserted, and so is the converse: ordinary agent failure text is **not** infra. Named regression cases pin the exact strings observed in real incidents. | `tests/unit/test_fault_classifier.py` (`::test_infra_signature_family_classifies_infra` and `::test_ordinary_agent_failure_text_is_not_infra`, both parameterised, plus the `::test_regression_*` cases) |
| An operator-initiated termination is never an infra fault, and never enters the retry loop, whatever the text says. | `tests/component/engine/test_operator_abort_carve_out.py` (`::test_operator_abort_beats_every_infra_signal`, `::test_operator_abort_never_triggers_the_infra_retry_loop`, `::test_stale_interrupt_with_nothing_running_does_not_shield`) |
| A secret value never reaches `output.jsonl`, `events.jsonl`, `GET /logs` (tail or follow), the host-side on-disk merge, or the hub's dead-run fallback — while a non-secret sentinel passes through untouched, so redaction is not overzealous. | `tests/component/engine/test_secret_redaction.py::test_secrets_redacted_from_output_events_and_logs` |
| Credential *values* never appear in a prompt, an event, stdout or an API response; only names do — including through full CRUD with read-back. | `tests/component/engine/test_creds_prompt.py`, `tests/component/engine/test_creds_placement.py`, `tests/component/engine/test_creds_api.py`, `tests/component/engine/test_creds_guidance.py::test_source_files_have_no_stray_secret_and_pattern_present` |
| A reflect phase that produces no report is recorded as a failure, not silence — including the clean-exit-wrote-nothing case. | `tests/component/engine/test_reflection.py::test_reflect_that_writes_no_report_is_recorded_as_a_failure`, `::test_reflect_agent_error_is_recorded_as_a_failure`; `tests/component/cli/test_cli_status_reflect.py` for the operator surface |
| Reflection never rewrites how the job ended, and gets its own capped budget rather than the job's. | `tests/component/engine/test_reflect_infra_retry.py::test_reflect_gets_a_capped_outage_budget_every_other_phase_does_not`, `::test_operator_abort_keeps_its_veto_over_reflect`, `tests/component/engine/test_reflection.py::test_reflect_runs_after_terminal_state_leaves_run_state_untouched` |
| The completion hook cannot change the outcome. | `tests/component/engine/test_on_complete_cmd.py::test_hook_nonzero_exit_logged_but_state_verdict_and_exit_code_unaffected` |
| Every `ralphctl` verb the tutorial uses really exists in `--help`, and the tutorial's steps stay in the order an operator would follow them. | `tests/component/docs/conformance/test_command_surface.py::test_the_documents_state_what_the_parser_accepts` (the `tutorial.verbs-exist-in-help` and `tutorial.steps-in-order` clauses) |
| Every flag, subcommand invocation, route and response field the reference docs document really exists in the code — a documented-but-nonexistent `--flag`, `ralphctl <verb> <action>`, route or JSON field fails the suite, with a message naming the clause. | `tests/component/docs/conformance/test_command_surface.py::test_the_documents_state_what_the_parser_accepts` (the `cli.flags-exist[...]`, `cli.invocations-exist[...]` and `cli.option-rows-name-their-own-command` clauses), `tests/component/docs/conformance/test_name_claims.py::test_every_name_a_document_claims_is_a_name_the_code_has` (the `api.*` and `names.*` clauses), and each module's `::test_a_drifted_document_fails_naming_the_clause` keeping the demonstration |
| No prompt file narrates its own revision history. | `tests/unit/test_prompt_lint.py::test_no_revision_history_phrases_in_prompts` |
| The hub ships with no build step: the static bundle contains no npm/node build artifacts. | `tests/component/hub/test_cli_ui.py::test_static_bundle_js_has_no_npm_or_node_build_artifacts` |
| The shipped default retry schedule really rides out a 30-minute outage. | `tests/component/engine/test_v05_definition_of_done.py::test_defaults_can_ride_out_a_thirty_minute_outage` |

### 14.4 Running the suite

```
pip install -e '.[dev]'
pytest                                    # everything available
pytest -m 'not docker and not browser and not nightly'    # everything outside the lanes
pytest -m docker                          # needs a reachable docker socket
pytest -m browser                         # needs playwright-cli on PATH
pytest -m nightly                         # the nightly lane's own nodes
ruff check .                              # line-length 100, target py311
```

`pyproject.toml` sets `testpaths = ["tests"]` and `asyncio_mode = "auto"`, so a
bare `pytest` from the repo root is the whole invocation and `async def` tests
need no decorator. There are no `addopts` and no deselection by default:
**a plain `pytest` runs every tier it can**, which is the right default for a
suite whose heavyweight tiers skip themselves when unavailable.

Cost is measured, not quoted here: the "Budgets" section of `docs/testing.md` states the sweep timing
targets (the plain gate and `ci/verify-task`) and the collected-count ceilings, and the measured wall
clocks live in the run's artifacts, never in a document. The pure-unit and consistency modules are
effectively free and are the right thing to run on every edit. CI is Jenkins (`docs/ci.md`): the gate runs the sharded unit, component and
e2e-gate layers, and the full matrix adds the extended shards.

---

## 15. Deferred

Deliberately not built. Each of these is a decision with a reason, not a gap
nobody noticed.

- **PID-namespace isolation of agent iterations.** v0.7 closed the hazard that
  made this urgent — an iteration signalling the *engine* — with the uid boundary
  of §13.4, which is kernel-enforced, costs the agent nothing it legitimately
  needs, and is a Dockerfile plus a `setresuid` pair. What a namespace would still
  add is a different capability, not more protection: an iteration in its own PID
  namespace lets the engine distinguish "stop this one iteration" from "the whole
  container is being torn down", and it also contains the
  `docker`-commands-filtered-on-a-label variant of the same hazard, which no uid
  can. Still deferred, and no longer load-bearing for containment. A `SIGKILL` from
  inside the container does still reach the running `pi` subprocess — that is the
  agent's own iteration, and requirement A1's prompt rule is the answer to it,
  because an iteration ending itself costs one iteration and not the run.
- **Remote/daemon mode.** `--api-bind` plus `--api-token` already make running
  ralphd on a server and driving it over the network *possible*. Making it
  *nice* — TLS, discovery, a multi-run daemon — is deferred, because the missing
  pieces are the ones that must not be improvised.
- **Agent runtimes beyond the `pi`, `claude-code` and `codex` harnesses** (opencode,
  for one). The three share the `AgentRunner` interface and each has its own runner
  (`PiRunner`, `ClaudeCodeRunner`, `CodexRunner`). A further runtime costs a wrapper,
  an event normaliser, a billing basis and a refusal family of its own (§8.3), so one
  is added for a use case that needs it, not for coverage.
- **Parallel-job orchestration and queueing.** Out of scope on purpose: every
  CLI verb has `--json`, `start` is asynchronous, and `watch` exits at the run's
  real terminus, which is deliberately sufficient for an external orchestrator —
  a human, a script, or another agent. An internal scheduler would duplicate
  that and own new failure modes.
- **First-class named env-wiring profiles.** Reusable `--forward-env`/creds
  bundles referenced by name at `start`, analogous to LLM profiles. The per-run
  persistence (`llm-wiring.json`, `env-wiring.json`) records only what was
  resolved for *that* run, so operators repeat the same multi-flag
  `--forward-env`/`--llm-env`/`--env` incantation on every launch. Worth
  building on the second profile-shaped use case, not the first.
- **Publishing the Docker image and the wheel.** The image builds locally and is
  content-hashed (§3.2) — including from a `pipx`-style install, whose wheel
  ships the image inputs as package data — and the `-m docker` tier proves the
  built image runs. What is deferred is the *publishing* pipeline: nothing pushes
  a tag to a registry or a wheel to PyPI, so `--image` names a locally built tag
  and there is no `ralphd` to install from an index yet.

---

## 16. Open questions

Genuinely unresolved, with the trade-off as it currently stands.

1. **Does the outage budget belong per-episode or per-job?** It is per-episode:
   `_reset_infra_episode()` clears the attempt counter, the accumulated wait and
   the instant-failure streak the moment any iteration reaches the model, so a
   job hitting a short glitch every hour is never starved by the earlier ones.
   The cost is that there is no ceiling on *total* time lost to a flapping
   endpoint — twelve separate near-budget episodes are permitted where one long
   one is not. A per-job cap would bound that, at the price of failing a job
   that was, by every local measure, recovering fine.
2. **Should a derived cost ever be shown without its marker?** It never is:
   host-side pricing lands in its own `costDerivedUSD` field, carries
   `costDerived`, and renders as `~$0.45 derived` everywhere. That is right for
   auditability and slightly hostile for budgeting — an operator comparing two
   runs reads `$0.56 + ~$0.45 derived, partial (rest unavailable)` when the
   question was "what did this cost". A single blended number answers that
   question and is also exactly the kind of quiet estimate the marker exists to
   prevent. An explicit opt-in ("show me blended totals, I know what I am
   reading") is the shape of a fix, not yet a decision.
3. **How much autonomy should the agent have over its own container?** A great
   deal: with `--allow-docker` it can inspect, and in principle delete, the
   container it is running in. The mitigations are identification
   (`ralphd.role`, `RALPHD_SELF_CONTAINER_ID`) plus prompt guidance, and
   identification only helps an agent that chooses to use it. Every alternative
   costs something real — a socket proxy cannot meaningfully restrict `run`;
   dropping the socket removes the toolchain-in-a-sibling pattern that makes a
   thin image viable; PID-namespace isolation (§15) helps with signals but not
   with `docker rm`.
4. **Should the retroactive scrub reach a dead run's snapshot?** Write-time
   scrubbing is the accepted host-side guarantee, because the only way to give
   an off-engine reader the retroactive catch is to persist the redaction map,
   which would put every secret value on disk in plaintext beside the transcript
   it protects — strictly worse than the gap. The gap is narrow and real: a value
   added as a credential *after* a transcript line already quoted it stays
   visible in that run's on-disk snapshot once its container is gone. Either the
   gap stays, or secrets-at-rest get a real mechanism (a keyring, an external
   secret manager) that the map could then safely use — a larger decision than
   this one.

---

## 17. Answered questions

Questions that stood in §16 until a wave had the evidence to settle them. They
are recorded here with the answer and what it was decided *from*, rather than
edited in place in §16, so the reasoning that closed one is still readable next
to the reasoning that opened it. §16's remaining questions renumbered when an
entry moved out of it; each entry below names the number it used to carry.

1. **Can a provider-side stream abort mid-iteration be told from an operator's
   abort?** (§16 question 1 through v0.6; answered by task 014, #49 part 2;
   refined by task 117, steering 005, `selfdev-v09-fsm-loop`.)
   **Yes, for the case that mattered, and from the error's shape, not a
   clock.** Not from the text alone — `pi` records both as the bare in-band
   error `aborted` — so the ladder decides it from the loop's own bookkeeping
   plus the rest of the iteration's own signal: with an abort recorded it is
   `"work"` and never retried (§8.2 step 2); with a signal after traffic it
   is `"signal"` (step 5); with traffic, a clean exit and no recorded abort
   it is `"infra"` (step 6, retried and refunded), **at any duration**.

   Task 014's first answer used a duration bound instead of the exit-code test
   above: `faults.ABORTED_STREAM_MAX_DURATION_S` (120s), derived from a SAMPLE
   OF ONE. In `selfdev-v06-release`, iteration 145 recorded `error: aborted`
   with `faultClass: "work"` **39 seconds** into a 45-minute
   `iteration_timeout_s` — the leading edge of a DNS outage whose next five
   iterations matched an infra signature and were correctly retried and
   refunded. The constant was set at 120s: three times that observed 39s.
   Task 014 itself flagged the residual it left: "the same shape more than
   120s in" still classified `"work"`.

   That residual is exactly what cost `selfdev-v09-fsm-loop` an approach.
   Every one of that run's 15 bare-`aborted`-after-traffic incidents was a
   genuine provider-side abort; 14 of the 15 landed *above* 120s (115s, 156s,
   173s, 174s, 218s, 272s, 279s, 307s, 339s, 364s, 530s, 800s, 996s, 1439s,
   2542s), and three of them in a row (94/100/101) tripped the stagnation
   guard and failed the approach for a plan that was not actually stuck. A
   duration bound calibrated on one 39s sample could not have been raised to
   fix this without failing on the next outage that ran longer still — a
   provider can hang up on a stream at any point, so the population of
   genuine abort durations has no upper bound to calibrate a clock against.
   Task 117 retired `ABORTED_STREAM_MAX_DURATION_S` and decided step 6 on
   shape alone instead: a bare `aborted`, a clean `exit_code == 0`, traffic
   present, no signature, not interrupted, no abort recorded. An agent that
   fails at its own work reports what failed; it does not exit 0 with the
   single word "aborted" as its whole error text, whatever the duration.

   What is deliberately *not* answered: the residual shape this still
   misclassifies. See §8.2's "What is left, deliberately".

2. **Should the reflection diff ever be applied automatically?** (§16 question 6
   through v0.6, question 5 after task 014's move; answered by tasks 028, 041
   and 029, requirement P.) **No — and it no longer has to be, because an
   operator can now apply it in one command.** `suggestions.diff` stays a
   proposal by construction: nothing in the loop applies it and the reflect
   prompt still forbids the agent from doing so, so every run remains
   reproducible against prompt material that was known before it started. What
   that cost, until v0.7, was the whole self-improvement loop: v0.6's diff was
   read by hand and retyped as eight GitHub issues, which is exactly Phase 0 of
   this wave's PRD. `ralphctl suggestions <id> [show|apply --yes]` (§10.1)
   closes the gap from the *host* side — it plans a diff against a checkout,
   prints the diff and the files it would touch before the single all-or-nothing
   writer runs, refuses what does not fit naming the hunk, and leaves the **next**
   `start` to build the changed tree, because the content hash of `src/ralphd/`
   moved. The loop never gains write access to its own prompts; an operator's
   explicit `--yes` does.

   **Never mid-flight**, and that is a refusal rather than a convention: an
   `apply` is refused, exit 1, while any run recorded non-terminal *whose
   container is really running* is tied to the target tree — either because
   `host.json`'s `imageHash` says it is executing the image built from exactly
   this tree, or because the tree is (contains, or sits inside) its mounted
   workspace. The first tie is the subtle one: the write cannot reach the live
   container at all, since the prompts are baked into its image, and that is the
   damage — the checkout would silently stop describing the run being watched.
   No override exists because none is needed: `--target` a copy, or wait, and
   the diff still reaches a job only through the next `start`.

   **Two runs proposing edits to the same prompt** are refused with both diffs
   named, never merged: while another run's `suggestions.diff` also still applies
   to a file in this plan, `apply` exits 1 naming that run, its diff and the
   shared paths. Applying both would not corrupt anything — the matcher is
   context-exact — it would produce a third version of the prompt that neither
   run proposed and no one reviewed as a whole, and nothing would say so.
   `--ignore-conflicts` is the operator's explicit "this run's suggestions win";
   the diff that lost is then re-planned against what was actually written and
   refused by the matcher (`the change is already present`, `no such context`)
   rather than quietly landing on top. A sibling diff that no longer applies is
   not a conflict at all: it can never be written, so it can take nothing.

   **Taking six of eight suggestions** is `--only PATH` (repeatable, task 030,
   requirement P part 3): a selection by whole file, made on the parsed diff
   *before* a plan exists (`patch.select_patches`), after which everything
   downstream — the plan that is printed, both refusals above, the
   all-or-nothing writer — sees only what was selected. That is the opposite of
   writing the hunks that happened to apply: the tree that lands is one the
   operator named and was shown, and the files left out are printed beside the
   plan (and in `--json`'s `skipped`) so a partial apply announces itself.
   Hunk-level selection is refused, with the reason: a `@@` header is not a
   stable name to select by, since the same file's hunks renumber the moment one
   of them applies, while a path is exactly what the plan prints. A `--only`
   path the diff does not touch is a usage error listing the paths it does
   touch, never a quiet apply of the rest. The hub surfaces none of this: it can
   read `suggestions.diff` as an artifact and nothing else, so applying the
   loop's own material stays an act typed at a terminal.
