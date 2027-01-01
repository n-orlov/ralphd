# ralphd Container API

Each job container serves this HTTP API (default `:7777`, published to
`127.0.0.1:<host-port>` by `ralphctl`). Content type is JSON unless noted. When an
API token is configured, every route requires `Authorization: Bearer <token>` and
replies `401` otherwise. **This is an operator opt-in and is orthogonal to the
container boundary below** — see "The container boundary" for the gate that
holds by default, with or without `--api-token`.

Errors are JSON in FastAPI's `{"detail": {...}}` envelope, and the body inside
it is problem-*shaped* — `{"title", "status", "detail"}`, built by the one
helper `ralphd.engine.api.problem`. It is not RFC 7807 on the wire: there is no
`type` member and the media type is plain `application/json`. The one route-less
reply is the auth middleware's `401`, which has no `detail` envelope around it:
`{"title": "unauthorized", "status": 401}`.

## The container boundary (requirement A, #62)

An iteration (the agent process the engine spawns for planning/worker/
verify/review/reflect) runs inside the same container and network
namespace as the engine's own control-plane API, over the same loopback
port an operator's `ralphctl` also reaches. Fact 5
(`docs/prds/v0.9-declarative-loop.md`) measured a probe agent doing nothing
but reading its own environment reaching every mutating route below — the
iteration is not a sandboxed peer of the operator, and nothing in this
boundary claims it is a sandbox at all (fact 17: with a real docker socket
mounted, an iteration that wants the control plane badly enough can reach
it some other way; what this closes is the one demonstrated, cheap route).

Two independent gates, and only the second is the boundary:

- **`api_token`** (`Authorization: Bearer <token>`) — optional, operator
  chosen (`ralphctl start --api-token auto|<value>`), and when set it gates
  *every* route, mutating or not. Unset by default. This predates
  requirement A and is unaffected by it.
- **`control_token`** (`X-Ralphd-Control-Token: <token>`) — gates *only*
  the mutating routes listed below, and `ralphctl start`/`resume` provision
  one **unconditionally**, whether or not the operator ever passes
  `--api-token`. `PiRunner` never hands a spawned iteration's process the
  coordinate that would let it construct this header
  (`RALPHD_CONTROL_TOKEN` is one of the names `engine/config.py`'s
  `CONTROL_PLANE_ENV_VARS` strips — same mechanism as `RALPHD_PORT` and
  `RALPHD_API_TOKEN`, task 003), so an iteration's own HTTP client can never
  present it — asserted per route in
  `tests/component/engine/test_control_plane_auth.py`.

**Mutating routes** (require `control_token` when one is configured, i.e.
unconditionally for any run started or resumed by `ralphctl` after task
004): `POST /steering`, `POST /rule`, `POST /answer`, `POST /reopen`, `POST /interrupt`, `POST /tasks/{task_id}/undefer`, `POST /pause`, `POST /resume`,
`POST /retry`, `POST /abort`, `POST /shutdown`, `PATCH /config/budget`,
`PUT /config/prompts/{name}`, `PUT`/`DELETE /config/skills/{name}`,
`PUT`/`DELETE /config/creds/{name}`, `PUT /config/llm`. This list is
code-derived, not hand-maintained: `tests/component/engine/test_route_inventory.py`'s
`EXPECTED_MUTATING` is exactly this set, checked against the live app's own
`app.routes` on every test run.

**Observation routes** (never gated by `control_token`; an iteration may
read all of these): `GET /healthz`, `GET /version`, `GET /status`,
`GET /tasks`, `GET /tasks/{task_id}/status-ruling`, `GET /prd`, `GET /notes`, `GET /iterations`,
`GET /iterations/{n}`, `GET /iterations/{n}/output`, `GET /logs`,
`GET /events`, `GET /artifacts` and `GET /artifacts/{path}`, `GET /config`,
`GET /config/prompts`, `GET /config/skills`, `GET /config/skills/{name}`,
`GET /config/creds`, `GET /steering`.

`--api-token` was never a container boundary and its docstrings/CLI help
say so: it is a network control (who on the network the operator exposed
the port to may call the API at all), not a defence against the iteration
running inside the same container the API is served from.

## The port the API listens on

The engine serves the API on `RALPHD_PORT` (default `7777`) at `RALPHD_BIND`
(default `0.0.0.0`). `RALPHD_PORT=0` asks the kernel for an ephemeral port: the
engine binds and listens on it itself, so nothing has to probe for a free
port first. Whatever port is bound, the engine reports it in the run dir's
`api.port` file: decimal digits and a newline, written atomically once the
socket is listening, never before. Each start removes the previous start's
file first, so a fixed port the engine cannot bind (another process holds it)
leaves no `api.port` at all. Read that file instead of guessing the port. It
is a run-dir file, not a `status.json` key.

## Conventions

- All state-reading endpoints work in every lifecycle state, including `idle` after
  completion — that is the point of idle mode.
- Mutating endpoints that no longer make sense (e.g. steering a `succeeded` job)
  return `409` with an explanatory detail.
- Timestamps are RFC 3339 UTC.

## Request headers

Two optional headers, both checked after the tokens (a refused token answers
`401` whatever they hold). A bad value of either header that the route checks
answers `400` (`{"title": "bad request", "status": 400, "detail": "invalid
<header> header"}`); the request has no effect and writes no event.

- **`X-Ralphd-Correlation-Id`** — every route. 1 to 128 characters from
  `A-Z a-z 0-9 . _ : -`. Every response repeats a valid one, a refused token's
  included. Each event the request's own handler writes carries it as
  `correlationId`; events written by another request or by the loop never do,
  so what the loop does later for this request (winding down after
  `POST /abort`, say) is not marked. A mutating request that carries one and
  passes the token and header checks also writes one
  [`api.request`](#get-events) event when it is answered, errors of its
  handler included. A read writes nothing: log correlated reads where you send
  them. Without the header, events are unchanged and there is no
  `api.request`.
  [`ralphctl`](cli.md#correlation-id) sends it when `RALPHD_CORRELATION_ID`
  is set. The hub's proxy passes on the header its own caller sent, and its
  `DELETE /api/runs/<id>` does the same for the requests of its teardown;
  neither adds one when the caller sent none. That delete answers a bad value
  `400` before any teardown.
- **`X-Ralphd-Principal`** — mutating routes (ignored on reads). 1 to 128
  characters of printable ASCII, no leading or trailing space. It names who
  sent the request and is recorded as `principal` on the request's
  `api.request` event. A steer also keeps it on its
  [record](#get-steering), a ruling in its [file](#post-rule), an
  [answer](#post-answer) on its record and waivers, and a
  [live budget change](#patch-configbudget) on its events. It is a name, not a
  credential: whoever holds the control token can claim any name. Without the header no record gets the key,
  and an absent key reads as "not attributed".

## Status & observation

### `GET /healthz`
Liveness. `200 {"ok": true}` — no auth required (the only unauthenticated route).

### `GET /status`
The one-call summary. Response:

```json
{
  "runId": "brisk-otter-1408",
  "engineVersion": "0.21.0",       // the running engine's own ralphd.__version__, written every process start (v0.21 requirement F.4, task 030), drift or not
  "workspaceVersion": "0.20.9",    // present whenever the workspace's own __version__ literal is readable, matching or not (v0.21 requirement G.3, task 035); absent only when the workspace names no version at all
  "schemaVersion": 1,              // run-dir schema this state was written under
  "state": "running",              // starting|running|paused|awaiting_input|finishing|exhausted|succeeded|failed|aborted
  "phase": "worker",               // planning|worker|verify|review|null; never "paused"
  "pauseReason": null,             // which engine park an `awaiting_input` run is in; null in every other state (an operator pause records `pausedBy`, not a reason)
  "pausedBy": null,                // v0.36: "operator" while `state` is `paused` (the only value; the engine never pauses itself); null otherwise
  "pauseNote": null,               // the operator's note given to `pause`, beside `pausedBy`; null when none was given
  "inputQuestion": null,           // v0.36: the question an `awaiting_input` run is waiting on; null in every other state
  "pauseDetail": null,             // always null on a v0.36 engine; a 0.35 run dir may carry a retired pause's sub-reason
  "approach": 1,
  "maxApproaches": 3,           // approach denominator; null for a pre-v0.6 run dir
  "model": "amazon-bedrock/eu.anthropic.claude-opus-5",  // model observed in use
  "modelRaw": "eu.anthropic.claude-opus-5",             // gateway id, when different
  "image": "ralphd:9f2c1a4b7d80",   // job image this run is running (see below)
  "imageId": "sha256:0f1e2d3c…",   // the image the container actually got
  "imageSource": "built",          // pinned|cached|built|unhashable|recorded|default
  "imageHash": "9f2c1a4b7d80",     // content hash it was tagged by; null if not content-derived
  "imageBase": null,               // base it was derived from, when it is a derived image
  "imageDockerfile": null,         // operator Dockerfile that base was built from
  "iteration": 7,
  "iterationsBudget": 50,
  "iterationsUsed": 7,
  "iterationsRefunded": {"infra": 2, "steer": 0, "adjudication": 0},  // earned refunds; survives a resume
  "verdict": null,                 // "verified" | "verified-with-residuals" | "unverified" | "unreviewed" | null while running -- also null for a non-terminal `exhausted` hold (v0.36 requirement G); settled (non-null, or the `exhausted` null) once `state` leaves `running`/`worker` for a hold or reaches `finishing`, task 012/#56; "verified-with-residuals" (requirement D.3) is a review VERIFIED verdict whose structured findings channel still carries one or more `severity: "residual"` entries; "unreviewed" is the narrower negative for an approach whose judging never produced a verdict, written in exactly three cases, all reached only when the iteration budget or the deadline is also exhausted at that point: (a) review never rendered a judgement at all -- review's own contract ladder exhausted with no readable verdict claim out of the hat (#209 defect 2, `reason`: "review never produced a parseable contract payload; no verdict was ever scored"); (b) review DID render `verified` (its `approach.verdict_recorded` entry stays `verified`), but the peer verdict gate produced no verdict on its first attempt or on any `judge_retry_max` retry (#300, `reason` names the gate: "verdict_gate: no verdict: output truncated, ..." or "no verdict: empty reply"), so `gateRejectionEnding` reads "no_verdict_output_truncated" and no `rejected` is recorded -- with budget left the gate is instead asked again under the infra outage budget (v0.36 F.3), ending "unreviewed" the same way once that budget is spent; (c) the review hat itself produced no verdict -- `stopReason: length` with no text, or its contract ladder exhausted on empty replies -- on its first attempt and on every `judge_retry_max` retry (#300, `reason` names review: "review: no verdict: output truncated, ..." or "review: no verdict: empty reply"), nothing is recorded for the approach (no `approach.verdict_recorded`) and `gateRejectionEnding` reads "no_verdict_output_truncated"; with budget left review is instead asked again under the same outage budget, ending "unreviewed" once it is spent. A deadline landing mid-review (self-loop exhaustion) carries `null` instead (v0.24 requirement B.2, #169, `reason`: "deadline during review"), not "unreviewed" -- the run holds `exhausted` and stays resumable. No writer overrides an operator abort, which keeps "unverified" -- SPEC.md §5.2 carries the full rule
  "exhaustedBudget": null,         // only while `state` is `exhausted`: "iterations" | "time" | "approaches" | "spend:<hat>" | "spend:<provider>" | "spend:total" | "spend:<hat>:approach" | "spend:<provider>:approach" -- the budget `resume` must top up, or the spent spend cap
  "reason": null,                  // why a non-succeeded run ended, including the `exhausted` hold's own note
  "onComplete": "idle",
  "createdAt": "2026-08-08T13:08:09Z",
  "startedAt": "2026-08-08T13:08:11Z",
  "updatedAt": "2026-08-08T14:02:33Z",
  "endedAt": null,                 // this episode's terminal write; reset when an episode starts
  "previousEndings": [],           // earlier episodes' {startedAt, endedAt, reason, verdict}, oldest first
  "deadlineAt": "2026-08-08T21:08:11Z",
  "infraWaitTotalS": 62.5,
  "pausedTotalS": 0,               // cumulative time credited back for operator pauses, task 016
  "health": "ok",                  // "ok" | "degraded"
  "infraWait": null,               // populated only while waiting out an infra outage
  "rateLimitWait": null,           // populated only while waiting for a rate-limit window to reset
  "rateLimitWaitTotalS": 0,        // cumulative rate-limit wait; written once a wait has happened
  "reflect": null,                 // absent/null until the reflect phase ends, see below
  "currentIteration": {
    "number": 7, "phase": "worker",
    "model": "anthropic/claude-opus-5",
    "startedAt": "2026-08-08T14:02:33Z"
  },
  "tasks": {"total": 9, "completed": 4, "inProgress": 1,
            "pending": 2, "validationFailed": 1, "failed": 1,
            "failedRequirementUnmet": 1},   // sub-counts, see below
  "tasksStale": false,             // see "Stale task reads" below
  "tasksSource": "file",           // absent|file|last-good|unreadable
  "steering": {"pending": 0, "consumed": 2},
  "unconsumedSteering": [],        // steering files still pending at the terminal write
  "steerSettled": null,            // last steer-hat settle claim: null, or {"settled", "at", "notes"} -- task 013, #98
  "usage": {
    "input": 812345, "output": 90123, "totalTokens": 902468, "costUSD": 14.20,
    "byPhase": {
      "planning": {"input": 40000, "output": 4000, "totalTokens": 44000, "costUSD": 0.60},
      "worker": {"input": 700000, "output": 80000, "totalTokens": 780000, "costUSD": 12.00},
      "review": {"input": 72345, "output": 6123, "totalTokens": 78468, "costUSD": 1.60}
    },
    "byApproach": {
      "1": {"input": 812345, "output": 90123, "totalTokens": 902468, "costUSD": 14.20}
    },
    "byTier": {
      "normal": {"input": 812345, "output": 90123, "totalTokens": 902468,
                 "costUSD": 14.20, "iterations": 6}
    }
  }
}
```

The payload is the run dir's own `status.json` **verbatim**, plus the fields
only a live engine can add: the task counts and their `tasksStale`/`tasksSource`
provenance, the `steering` counts, and the host-recorded `image*` record. The
keys with no section of their own below:

| field | meaning |
|-------|---------|
| `schemaVersion` | the run-dir schema this state was written under; a run dir whose recorded version is newer than the engine build refuses to start (see `docs/architecture.md`) |
| `createdAt` / `startedAt` | the first status write of the latest engine start that passed every refusal / when the loop entered `running` in the CURRENT episode |
| `firstStartedAt` | optional; when the run's first episode entered `running`. Written once and carried unchanged by every later episode, while `startedAt` is rewritten by each. A resume of a run lacking it writes the run's earliest recorded start (the first `events.jsonl` line or the earliest `previousEndings[].startedAt`/`startedAt`), or none when no start is on record, never its own or another later episode's start. Absent on a run recorded before the field existed and not yet resumed |
| `updatedAt` | last write of any field — every `update_status` stamps it |
| `endedAt` | this **episode**'s terminal write; `null` while the run is still going, and reset when a resumed episode starts (so it can never predate `startedAt`). Written the moment the outcome is settled, which with `reflect: true` is *before* `state` becomes terminal -- see `pendingTerminalState` |
| `pendingTerminalState` | present only while `state` is `finishing` (task 012, #56): the terminal state (`succeeded`\|`failed`\|`aborted`) this run is going to become the moment the post-terminal `reflect` iteration is over. `verdict` is already the settled value at that point too -- nothing after `state` becomes `finishing` can change either one |
| `reason` | why a non-succeeded run ended, including the `exhausted` hold's own note (v0.36 requirement G); also episode-scoped, so a resumed run never reports the previous engine's reason |
| `faultClass` | present only on a run that ended on an engine-level infrastructure fault (v0.41 requirement H.3): `"record_write"` when the protected task record could not be written after one repair and retry, or when engine startup could not migrate the authoritative record into an empty record mount (state `aborted`, resumable with `ralphctl resume`); episode-scoped, so a resumed run never reports it |
| `exhaustedBudget` | present only while `state` is `exhausted` (v0.36 requirement G): `iterations`, `time` or `approaches`, the budget that ran out, or (v0.39, #321) `spend:<hat>`, `spend:<provider>`, `spend:total`, `spend:<hat>:approach` or `spend:<provider>:approach`, the spend cap that was spent (a per-approach cap on the last approach). For `iterations`, `time` and `approaches`, `ralphctl resume` is refused unless it tops up exactly that budget (`--iterations`, `--timeout`, `--approaches`); for a `spend:` reason it is refused naming each cap still spent with its spend until `budget --spend`/`--spend-approach` lifts it, and none of those top-ups does; the key is removed when the run resumes. A run directory written by 0.35 that held at its deadline reads as `exhausted` with `iterations` or `time`, taken from its recorded `reason` |
| `ending` | present only on a run that ended `failed` for a named structural cause rather than a verdict (v0.36 requirement F). `"unschedulable_task_graph"` (written by engines before v0.46 only): a second `dependsOn` cycle or unresolvable edge on the same approach, after the uncharged same-approach replan the first one took. `verdict` is `null`, `reason` names the offending edges, and `ralphctl resume` continues the run once the graph is repaired. The rate-limit-ceiling ending: the rate-limit waiting ceiling (`rate_limit_max_wait_s`) was reached (v0.36 F.4); `ralphctl resume <run> --rate-limit-wait +N` raises it and continues. The refusal ending: the provider refused an iteration (v0.36 F.5); the `reason` names `PUT /config/llm` and `ralphctl resume`. Cleared when a new episode starts. Absent otherwise |
| `graphFaultApproaches` | the approaches that already took the uncharged graph-fault replan (v0.36 requirement F.2) — `[<approach>, ...]`, written by `LoopSupervisor._self_heal_graph_fault` so a fresh process sees it. A second graph fault on an approach listed here parks the run (`inputQuestion.deadEndKind: no_selectable`, which also carries `edges`). `graphReplan` (`{id, approach, note, owed}`) holds the replan still to be made and is removed once planning delivers a plan; that plan carries the `id` as `graphReplan` in `tasks.json`, so an engine that dies in between does not replan again |
| `reminderSeries` | present only while a run is parked: `{nextAt, gapS, sent}`, when the next reminder is due, the gap that ends there in seconds and how many were sent |
| `inputQuestion` | present, non-`null`, only while `state` is `awaiting_input` (v0.36 requirement C.1); `null` in every other state, and cleared when the park is answered, released by an applied reopen of a task it names, or the run is aborted. The engine writes it in the same `status.json` write as `state`, before it waits. `questionId` names this one park: its `input.parked` and its `input.answered` repeat it, so an engine that is resumed over the park knows whether the question was told and answered, and carries an answer on record out without asking again (absent on a question an engine before 0.46 asked). `kind` is `"findings"`, `"secret"`, `"petition_hold"`, `"verified_unchanged"` or `"dead_end"` (v0.41 A; `trigger` `"dead_end"`, plus `deadEndKind`, `tasks`, `waitingTasks`, `deadTasks`, `saw`, `commands` and `text`, [below](#post-answer); the `pauseReason` it records is the findings park's key). On a `findings` park `trigger` is `"incurable"` (a blocking finding is `curable: false`), `"reviewer_escalation"` (the reviewer set `raise_operator_gate`) or `"cure_rounds_spent"`, and `judge` is `"review"` or `"verdict_gate"`. The four non-findings kinds never expire (`expiresAt` `null`, `onTimeout` `"never"`, `findings` empty) and their `trigger` equals the park: `"commit_secret"` for `secret` (`judge: null`, plus the hit's `sha`, `part`, `variable`, `baseSha` and `headSha`, never the value), `"petition_hold"` for `petition_hold` (v0.38 A.5; `judge: null`, plus `heldTasks` -- each held petitioned task with its petition and dependents -- and the question `text`) and `"verified_unchanged"` for `verified_unchanged` (v0.38 B.2/B.3; `judge` is `"review"` or `"verdict_gate"`, the judge that was not dispatched, plus `heldTasks` -- each non-terminal task with what blocks it --, `reviewStateKey` -- the unchanged key, `{head, tasks}`: the workspace HEAD sha and the sorted `[task id, status, settled]` triples -- and `text`). `findings` has one `{id, clause, severity, curable, text}` per blocking finding: `id` is `F<n>` in the judge's finding order and `text` is the finding's evidence. `cureRoundsUsed` / `cureRoundsAllowed` are the cure passes this approach has taken (review's plus the gate's) and `cure_pass_ceiling`; `approach` / `maxApproaches` locate the park; `parkedAt` and `expiresAt` are UTC timestamps -- `expiresAt` is the park time plus the input timeout (60 minutes by default) and `null` when the timeout is `0` or the kind is not `findings`. `onTimeout` is what the engine does when `expiresAt` passes unanswered: `"cure_now"` (cure from the remaining allowance), `"next_approach"` (archive and replan), `"exhausted_approaches"` (no approach is left) or `"never"` (a non-findings kind, which waits for its answer). A park raised by a plan phase's gate (the phase review or its peer gate, PRD v0.37 D.3) also carries `planPhase`, the phase's id; the answer is carried out inside that phase (K >= 1 cures in it, every blocking finding waived sets its gate `passed`, K = 0 archives the approach and replans), and a park from the final review or the final peer gate has no such key. A final review's findings park may also carry `unruledPetitions` (PRD v0.42 B.1, additive): the obligation of every petition that review was put and gave no CONFIRMED/REFUTED ruling. An answer that waives every blocking finding (outcome `verified`) is refused while any of them is still an unsettled `petitioned` task. The key is absent when the review ruled on every petition. Entering the state emits `input.parked` (see Events). The hub's `GET /api/runs/<id>` carries it as `parkedQuestion.inputQuestion` for every `awaiting_input` run and `parkedQuestion: null` for every other state |
| `deadEnd` | present only while a detected dead end is being handled or is parked (v0.41 A): `{kind, tasks, approach, state}`; `kind` is `unreachable`, `no_selectable`, `stagnation` or `validation_exhausted`, `state` is `resolving` while the resolver works and `escalated` once the dead end is with the operator or follows its fallback. Absent when there is none |
| `deadEndResolutions` | present once the resolver was first dispatched (v0.41 B.6): `{run, tasks}` -- how many times it was dispatched in the run and, per task id, for each task a dead end named; read back on `resume` and counted against `dead_end_resolutions` (default 6) and `dead_end_resolutions_per_task` (default 2). Also in `ralphctl status --json` |
| `planPhase` | object \| null | PRD v0.37 F.2/F.3 (#313): the active plan phase, `{id, title, index, count, gate}` -- the earliest phase whose gate is not `passed` (the last phase once every earlier gate has passed), `index` 1-based of `count` phases, `gate` that phase's gate state (`closed`, `reviewing` or `passed`) -- and `null` on a plan without `phases`. Every `status.json` the engine writes carries the key (derived from the persisted plan, an explicit `null` before any plan exists and on a plan without phases, never merely missing), and it is rewritten whenever the engine writes `tasks.json` (a new plan, every gate move); `GET /status` recomputes it from the same plan read as the task counts. The gate's moves are the `phase_gate.due`, `phase_gate.passed` and `phase_gate.rejected` events (see Events), each carrying `planPhase`, `approach` and `round` (`phase_gate.rejected` also `blockingFindings`) |
| `spendCaps` | array | v0.39 (#321): present only on a run with spend caps -- one entry per capped hat, then one per capped provider (v0.40), then `total`: `{hat, kind, notional, label, overall, perApproach, line}`. `hat` is the cap's key and `kind` is `hat`, `provider` or `total`; a `kind: provider` entry also carries `hats` (the hats whose models run on that provider, in lineup order) and `inert` (`true` when no model of the lineup is on it: an unused cap accepted from the registry or a template). A provider entry is `notional` when any of its hats is; its `line` names the hats, e.g. `aigw-openai (worker, verify, review)  $21.40 / $100 overall`, and ends `(unused, inert cap)` when inert. `overall` and `perApproach` are each `{cap, spend, source}` (USD; `perApproach` is the current approach's counter) or `null` when that level has no cap. `notional` is `true` when the hat's route bills nothing per token (a subscription, or a route declared free): its `spend` is the list-equivalent price, not a bill (`total` is notional when any hat is). `line` is the one-line rendering `ralphctl status` prints, e.g. `review  $38.10 / $150 overall · $12.40 / $50 this approach  (notional, list-equivalent)`. Computed per request from the run's caps and `status.json`'s `spend`; the key is absent (not empty) on a run with no caps. `ralphctl status --json` carries the same entries; the hub's `GET /api/runs/<id>` carries them as `status.spendCaps` plus `status.spendBars` -- one `{hat, kind, level, label, cap, spend, percent, notional, text}` per cap (`kind` is `hat`, `provider` or `total`; `level` is `overall` or `per_approach`, `percent` is spend over cap clamped to 0..100), which the run detail draws as one bar each, notional spend marked. A capped provider gets its own bars beside the hat bars with `kind: provider`, `hat` the provider name, `label` the provider and its hats (`aigw-openai (worker, review) overall`), plus `hats` and `inert`; a run with no caps has neither key |
| `liveSiblings` | integer \| null | v0.38 requirement E.2 (#319): NOT served by the engine -- `ralphctl status` (and its `--json`) host-merges it, like `dockerAccess`: for a run that is not running (terminal or `exhausted`), the number of running `ralphd.run=<run>` containers (under the run's [label prefix](cli.md#installations-and-the-label-prefix)) that a reap would take (`0` when none remain), else `null` (the run is running, or docker could not answer). A non-zero count also prints a `warning:` line. Those labelled `ralphd.reap=no`, which no reap removes, are counted apart as `liveKept`, present only when not zero. The engine removes the run's labelled siblings itself when it ends -- see the `siblings.reaped` event |
| `inputAnswer` | the answer `POST /answer` accepted (v0.36 requirement C.3): `outcome`, `judge`, `approach`, `waived`, `accepted`, `cureRounds`, `approachesGranted`, `questionId`; written before the park is released and cleared by the parked step as it carries the outcome out; `null` otherwise. A report only: after a restart the engine acts only on its own protected record of accepted answers (SPEC §4.2) |
| `previousEndings` | earlier episodes' endings, oldest first — `{startedAt, endedAt, reason, verdict}` per superseded ending (`startedAt` is the start of the episode that ending closes; optional, absent on an entry recorded before the field existed), `[]` for a run still in its first episode, capped at the 50 most recent. Kept because the terminal `state` event in `events.jsonl` records the state but not the reason or verdict |
| `termination` | present once the run was told to stop — see below |
| `iterationsUsed` | the **charged** iteration count: raw attempts minus infra AND steer refunds (task 014, #98). `iteration` (the raw number of the attempt running now) is the higher figure whenever anything was refunded, and `iterationsUsed` is what every budget surface prints and what `PATCH /config/budget` validates against |
| `iterationsRefunded` | `{infra, steer, adjudication}` — the refunds this run has earned, written as they are earned and read back by the next engine process, so a `resume` (or an auto-resume after a crash) no longer re-charges refunds granted before it (issue #32). Absent, and read as zeroes, until the run earns its first refund; a pre-v0.7 run dir therefore keeps its recorded `iterationsUsed`. `infra` also counts the refunded attempts of a rate-limit wait and of a provider refusal (`faultClass` `"rate_limit"`/`"refused"`), and of a peer `verdict_gate` retry (`verdict_gate.retry`, below). Infra and steer refunds are subtracted from `iterationsUsed`; an adjudication episode's refund (v0.24 task 015, requirement E.1, #169, renamed this key from the retired off-budget grace review's own `grace`) is deliberately not (it stays visible as a used iteration) but is still subtracted from the budget comparison |
| `unconsumedSteering` | steering files still pending at the terminal write |
| `steerSettled` | the most recent `steer` hat iteration's own `settled` claim (`{"settled": bool, "at": timestamp, "notes": string\|null}`), `null` until the first one runs. `settled` is a harness-observable fact distinct from `done`: it means only "the hat processed this iteration's pending steering message(s) and applied its changes to the plan" -- it says nothing about whether the tasks it inserted or changed will pass. That verdict is the ordinary lifecycle's, read off those tasks' own `status` plus their `origin: "steer"` marker (task 011); the exit gate (`GET /tasks`, the terminal `state`/`verdict`) waits on THAT, never on this field (task 013, #98) |
| `steering` | live counts — `{pending, consumed}` over `steering/NNN-*.md`, added by the API rather than stored |
| `approachStartHeads` | the workspace HEAD an approach started at (v0.20.1 requirement A.1, task 001) — `{"<approach>": "<sha>"|null}`, written by `_approach_start_head` the FIRST time `_step_worker` reads it for that approach and read back unchanged on every later entry for the SAME approach — another iteration of the same process, an in-process resume, or a genuinely fresh process/`LoopSupervisor` over the same run-state tree — so the no-progress exhaustion "did this approach gain commits" comparison's own origin can never be silently reset to whatever HEAD happens to be at the moment of a restart. `null` for a non-git workspace, still recorded. Absent for an approach whose `_step_worker` has never run |
| `blockerSignatures` | per-approach worker no-progress blocker signature (task 101, #61) — `{"<approach>": "<signature>"}`, written the moment an approach fails on the no-progress guard; the `replan` guard compares the entry for the approach that just failed against its predecessor's, and a genuine match ends the run `failed` instead of spending another approach on the same structural wall — except on the last approach, which holds `exhausted` (`approaches`) instead (v0.36 requirement F.1). Absent for a run that has never stagnated |
| `blockerSignatureOrigins` | per-approach origin of the matching `blockerSignatures` entry (task 012, requirement C.2, #124) — `{"<approach>": "<guard>"}` (the no-progress guard's name), written alongside each `blockerSignatures` entry by `_record_stagnation_signature`. Task 003 (requirement C) ended plan-ingestion's use of this shared, approach-keyed map entirely — a zero-deliverable planning death deliberately never advances the approach counter, so the no-progress guard's name is the only value this map has ever held since; kept as its own field (rather than folded away) for the run history it already accumulated before task 003. Absent for a run that has never stagnated |
| `planningDeathSignature` | plan-ingestion's own two-strike signature (task 003, requirement C) — a normalised lexical-lint signature persisted directly on status.json, NOT keyed by approach, because a zero-deliverable planning death (an ingestion episode that produces no usable task at all) deliberately never spends a product approach; `_step_planning` compares a failing ingestion's signature against this field, unkeyed, to tell a genuinely repeated failure from a distinct one across consecutive planning attempts on the SAME approach. Reset to `null` the moment any ingestion succeeds. Absent for a run that has never had a plan proposal refused at ingestion |
| `planningDeathDetail` | the RAW ingestion-error text (task 007, requirement B.3, #135 wording preserved) paired with `planningDeathSignature` — quoted verbatim into the terminal reason when the two-strike guard fires on it. Absent for a run that has never had a plan proposal refused at ingestion |
| `planReviewRevisions` | per-approach peer plan-review revision counter (task 018, PRD requirement K, #101) — `{"<approach>": <count>}`, incremented each time the opt-in `plan_review` hat objects to a plan and a revision is still available; `_step_plan_review`'s `plan_review_revision_bound_reached` guard compares the entry for the current approach against `peer_plan_review_max_revisions` (default 2) to decide when the plan proceeds regardless of further objections. Absent for a run with `peer_plan_review: false` (the default) or one that has never had an approach objected to |
| `planReviewApproved` | per-approach marker that the peer plan review let the plan proceed (`approved`, or `plan_review_revision_bound_reached`) -- `{"<approach>": true}`, written by `_step_plan_review` (#161). `_step_planning(skip_planning=True)` on a resume takes `planning_skipped_plan_already_reviewed` -> `worker` when the entry is present (or when any task is already past `pending`), instead of re-running `plan_review`; `_step_plan_review` itself refuses a revision over a worked plan (`plan_review_revision_refused_work_recorded`) because ingesting a fresh proposal resets every task to `pending`. Absent for a run with `peer_plan_review: false` or one whose plan review has not spoken yet |
| `budgetWarned` | the run budgets (`iterations`, `deadline`) that were near at the last iteration boundary and have been warned about (`budget.warning`, see Events). Absent while empty |
| `midPlanReviewEpisodes` | per-approach mid-plan review episode marker (task 022, PRD requirement K.2, #169) — `{"<approach>": true}`, written by `LoopSupervisor._record_mid_plan_review_done` at dispatch — strictly before the episode's own `run_iteration` call is awaited — so an episode killed mid-flight (a crash, an operator interrupt, the job deadline cancelling the iteration task) still counts as spent and a resumed process never re-runs the ONE episode an approach is entitled to. `LoopSupervisor._maybe_run_mid_plan_review_episode` (called from the same `_step_worker` seam the mid-run petition-adjudication episode already uses) runs the episode once the declared fraction (`loop.MID_PLAN_REVIEW_FRACTION`) of the plan has already reached terminal-success, scoped to those requirements; its findings open a cure task per blocking finding through the existing `state.insert_cure_tasks` path. Absent for a run with `mid_plan_review: false` (the default) or one that has not yet reached the declared fraction |
| `midPlanReviewSuppressedPhased` | per-approach marker (v0.43 requirement A.5) — `{"<approach>": true}` — that the `mid_plan_review.suppressed_phased` event was emitted: a plan that declares phases never runs the mid-plan review, whatever `mid_plan_review` says; written for every phased approach, flag on or off, once per approach and once across a restart. Absent on an unphased plan |
| `preReviewGate` | per-pass gate records (v0.43 requirement A.3) — `{"<passId>": {"approach", "judge" (`review` or `verdict_gate`), "planPhase" (phase passes only), "cureTaskIds" (the pass's own cure tasks only, never a sweep, retake or evidence record it reopened), "heldTaskIds" (only when there are any: those reopened tasks, which, with every sweep task, are not selected while the record is open), "state" (`pending` waits for the pass's cure tasks and replacements to settle, a cure a replacement supersedes or a skipped one no longer counting, a replacement chain followed to its newest link and a split cure's children counted in its place; `running` is the gate episode, and a run stopped inside it runs the gate again; `repair` is a first run that failed, with the pass's one repair task named by "repairTaskId", the record staying open until the engine's rerun of the gate after the worker completes it; `passed`/`failed` end it; `replaced` was taken over by a later pass of the same scope), "exitStatus", "timedOut" and, on a failure, "outputTail" (redacted, at most 4,000 characters)}}`. Written only with `pre_review_gate_cmd` set, one record per granted cure pass of the final review, a phase review or the peer verdict gate |
| `workerSplitProposals` | per-approach worker split-proposal counter (task 021, PRD requirement N, #102) — `{"<approach>": <count>}`, the running total of tasks a worker's optional `proposed_tasks` contract field (`transitions.HAT_SCHEMAS["worker"]`) has actually inserted for that approach; `LoopSupervisor._apply_worker_proposed_tasks` refuses a proposal whole (never partially) once accepting it would push the total past `worker_split_budget_per_approach` (default 3). Absent for a run that has never had an accepted split proposal |
| `workerRepointUpdates` | per-approach worker `dependsOn` re-point counter (#209 defect 7) — `{"<approach>": <count>}`, the running total of EXISTING tasks a worker's optional `proposed_task_updates` contract field (`transitions.HAT_SCHEMAS["worker"]`) has actually re-pointed for that approach; `LoopSupervisor._apply_worker_task_updates` refuses a batch whole (never partially) once accepting it would push the total past `worker_repoint_budget_per_approach` (default 3). A separate counter from `workerSplitProposals` above because a re-point inserts no task. Absent for a run that has never had an accepted re-point |
| `steerRedeliveries` | per-MESSAGE steering redelivery counter (task 006, PRD requirement B.1, #122) — `{"<steering-file-name>": <count>}`, incremented each time a clean `steer` iteration honestly reports `settled: false` for that message: `LoopSupervisor._handle_unsettled_steering` UNCONSUMES the file (`RunDir.unconsume_steering`) so it is genuinely redelivered to the next actionable iteration, up to `steer_redelivery_max` (default 3) redeliveries. Once a message's count reaches the cap it stops being redelivered and is instead recorded settled-BY-EXHAUSTION, with the reason, in the internal steering ledger that `state.steering_ledger` renders into every following hat's prompt (`settledByExhaustion`/`exhaustionReason` entries — not fields of this endpoint's own payload). `settled: true` never touches this counter — it consumes exactly once, as before this task. Absent for a run that has never had a `settled: false` steer reply |
| `verdictGatePeeks` | v0.17 requirement D.5 (#125 A): a list of `{approach, iteration, calls}` entries, one per `verdict_gate` iteration (the ordinary `_step_verdict_gate` -- v0.24 task 015/E.1 retired its off-budget `_grace_verdict_gate` twin, the SECOND call site this used to name) whose OWN transcript contained a tool call reading past the gate's honor-system blindness (`iterations/`, `events.jsonl` or the per-iteration transcript file -- `state.detect_verdict_gate_peek`). A RECORDED OBSERVATION only: it never changes `verdict`, and a run can reach `succeeded` with a non-empty list here. Absent for a run with `peer_verdict_gate: false` or one whose gate iterations never peeked |
| `pauseReason` | v0.18 requirement D.1/D.2 (#142, task 036); v0.36 requirements C and F: which engine park the run is in, recorded together with `state: "awaiting_input"` and `inputQuestion` the moment the decision is made and cleared (back to `null`, with `state` back to `running`) when `POST /answer` answers it. The engine never writes `state: "paused"` itself; that is the operator's `POST /pause`, which records `pausedBy: "operator"` and no `pauseReason`. Values (SPEC.md §5.2's identifier table spells both keys): review's park key (v0.36 requirement B) — review's rejection-ladder park: a rejection with a `curable: false` blocking finding, a reviewer `raise_operator_gate`, or the approach's cure rounds spent holds before the approach is archived, ON by default (`JobConfig.operator_input_needed_pause`, disabled with `ralphctl start --no-operator-input-needed-pause`, which resolves the park at once with its unanswered outcome) so an operator can answer it (`ralphctl answer <run>`, `POST /answer`; a ruling is recorded but does not answer it, and a bare `ralphctl unpause <run>` is refused) before that spend happens, and `resume` re-enters `review` over the SAME approach, exactly like every edge above; and the gate's park key (v0.27 requirement C.1, task 008) — the peer verdict gate's own mirror, parked by the same ladder: a `verdict_gate` rejection with a `curable: false` blocking finding, or landing while the current approach's cure rounds (`cure_pass_ceiling` plus its top-ups, shared with review) are already spent, holds before the approach is archived -- every blocking-set shape (all-curable, mixed and all-incurable alike) -- ON by default through the SAME `JobConfig.operator_input_needed_pause` flag, and `resume` re-enters `verdict_gate` (never `review`, which has already spoken `verified` for this approach) over the SAME approach; like review's park, it is left by `ralphctl answer <run>` (or ended by `ralphctl abort <run>`). Beyond these two findings parks the only values are a plan phase's park, `"phase_gate_operator_input_needed"` (v0.37 D.3) -- a plan phase's park, recorded from `worker` when the phase review or the phase peer gate rejects a plan phase by the same ladder (an incurable blocking finding, a raised operator gate, or the approach's cure rounds spent), with `planPhase` on `inputQuestion` and on its `operator_escalation` event; it is left by `ralphctl answer <run>`, continuing at `worker` (`paused_resumed_phase_gate`) or `replan`, or ended by `ralphctl abort <run>`; the three non-findings parks below (`"commit_secret"`, `"petition_hold"`, `"verified_unchanged"`) and the dead-end park (v0.41 A), which records the findings park's own key, `operator_input_needed`, with `inputQuestion.kind: "dead_end"` (naming `deadEndKind` and the stuck `tasks`) telling the two apart; it never expires and is left by `ralphctl answer <run>` with no options after the operator repaired the plan, by an applied `amend <task> --reopen --file <ruling>` of a task its `tasks` names (the park is released with no separate answer; a reopen of another task leaves it held), or ended by `ralphctl abort <run>`: every other stop the engine used to take as a pause heals itself, is an infra fault under the outage budget that ends `failed`/`unreviewed` once it is spent, or ends `failed` with an `ending`; a 0.35 run directory that recorded a `pauseReason` loads as `awaiting_input` (SPEC.md §5.2). The task-boundary commit-secret-scan park (task 030, requirement I.3, #210; v0.36 C.5) records `pauseReason: "commit_secret"` from `worker` with `state: "awaiting_input"` and `inputQuestion.kind: "secret"` (`trigger: "commit_secret"`, `sha`, `part`, `variable`, `baseSha`, `headSha`, `expiresAt: null`, `onTimeout: "never"`), with no review verdict behind it: a worker iteration's own commit carried a known secret value, the push is refused and the assigned task is faulted `failed`, and the run holds. That pause emits NO `operator_escalation` event -- its record is the `commit_secret_scan` event (`sha`, `part`, `variable`, never the value) -- so the resume-into-`review` routing does not apply to it (the hub's `parkedQuestion` carries its `secret` `inputQuestion` and nothing else), and a ruling never releases it (v0.36 requirement D.1) -- only `ralphctl answer <run> --secret-handled` (`POST /answer {"secretHandled": true}`) does, or `ralphctl abort <run>` (`POST /abort`), which needs no answer, ends the run from it; the answer is refused while the commit scan of the offending range still hits. The worker then continues over the SAME approach. `"petition_hold"` (v0.38 A.5) is recorded from `worker` with a `petition_hold` `inputQuestion` when every actionable task waits only on unsettled `petitioned` tasks and the one prompt adjudication episode did not settle them; it emits no `operator_escalation` event, never expires, and is left by `ralphctl answer <run>` (`POST /answer` with no options) after an `amend --waive <task>`, `amend <task> --status validated|skipped` or `amend <task> --reopen --file <ruling>` ruling, continuing at `worker`, which re-reads the plan; the `--waive` and `--status` rulings leave the park held until the bare `answer`, but a `--reopen` whose task the park's `heldTasks` names releases the park by itself, with no separate answer (a reopen of a task the park does not name leaves it held), and `ralphctl abort <run>` (`POST /abort`) ends the run from it. `"verified_unchanged"` (v0.38 B.2/B.3) is recorded from `review` (`inputQuestion.judge: "review"`) when the final review would be dispatched on the review state key a deferred VERIFIED already judged, or from `verdict_gate` (`inputQuestion.judge: "verdict_gate"`) when the final peer verdict gate would be dispatched on the key its own earlier usable verdict judged; it emits no `operator_escalation` event, never expires, and is left by `ralphctl answer <run>` after a change (an `amend` ruling, a commit), continuing at the judge's own step, which first checks for a blocked task (a plan the change left holding one -- an `amend <task> --status skipped` on a task others wait on, say -- is the `unreachable` dead end, never judged) and then compares the key again, parking again when nothing changed. While a run is parked in any of these, the approach is **not** archived and `approach`/`phase` are left untouched; `ralphctl abort <run>` (`POST /abort`) from any park is the ordinary terminal write instead: `state: "aborted"`, `phase: null`, `pauseReason` and `inputQuestion` back to `null`, `approach` kept, no answer and no further dispatch. For review's park, the `operator_escalation` event that landed the park always carries the A.7 fields `taskIdsValidatedToPending`, `insertCount`, `costSpentThisApproach`, `tokensSpentThisApproach`, `approachOfMax` and `hubLink`, and also `nextStepIfUnanswered` (task 007, v0.26, #269) — `"cure_pass"` \| `"archive_and_replan"` \| `"finishing"` (cure task cure-01-05, PRD v0.27 requirement C.4, DoD 3, added the third value), a fresh, read-only prediction of which of the three the pause is about to take if never answered — `"finishing"` only when this approach is ALSO the run's last (`replanAvailable: false`): the pause archives this approach either way, but ends the run instead of replanning a fresh one, since `_step_review`/`_step_verdict_gate` only start a new approach when one is still budgeted. Task 011 (v0.27 requirement C.4, #275), extended by cure task cure-01-05 and widened once more by task 003 (this wave): that preview always names the edge `nextStepIfUnanswered` itself names, never the raw findings' own reopen prediction when the two disagree -- reads `taskIdsValidatedToPending: []`/`insertCount: 0` exactly when `LoopSupervisor._review_cure_pass_available` says no, whatever the reason: the current approach's cure rounds spent (the `escalation` text then names `ralphctl budget <run> --cure-passes +N\|N` as the lever that would change that outcome; a same-set or superset rejection with rounds left is not such a case, it spends a round and cures), or (task 003) the findings were never curable at all -- mixed, all-incurable, a criteria-tamper finding (no such note either, for the same reason). An incurable park therefore always reads the zeroed preview. The gate's park carries this SAME six-item payload too (task 011; it carried none before), always the zeroed preview, since that pause fires only on the ceiling-spent edge, and the budget note only for an all-curable rejection — a mixed or all-incurable one parks as `incurable` whatever the ceiling, so neither its `escalation` text nor its delivered notification digest names `--cure-passes`. Every pause that names the budget note names it identically in the event text and the delivered digest, and contrasts the cure edge with the edge an unanswered pause actually takes (archive-and-replan, or finishing the run on the last approach); A park whose trigger is `cure_rounds_spent` carries it too when the approach's spent cure rounds are what refuse its all-curable rejection a cure pass — and the hub's `GET /api/runs/<id>` shapes that same escalation into a `parkedQuestion` field for exactly these two reasons and no other, `null` otherwise — `{reason, approach, maxApproaches, approachOfMax, parkedAt, replanAvailable, blockingCount, residualCount, findings, consequence}`, where `findings` lists EVERY finding, blocking ones first (`id: "F<n>"`, the escalation's own numbering) then residual ones off the on-disk `review-findings.json` sidecar (`id: "R<n>"`), each `{id, severity, clause, evidence, cured_when, invalidates}` with its evidence whole, and `consequence` is `{taskIdsValidatedToPending, insertCount, costSpentThisApproach, tokensSpentThisApproach, nextStepIfUnanswered}` (see [cli.md](cli.md)'s `GET /api/runs/<id>` and SPEC.md §11.3). `null` (or absent) for every other run — an operator `POST /pause` records `pausedBy`, not this field |
| `pausedBy` | v0.36 requirement A.3 — who holds a `paused` run: always `"operator"`, written with `state: "paused"` the moment `POST /pause` takes effect (before the loop waits on it) and cleared to `null` by `POST /resume`. `null` in every other state. A `status.json` field only, not part of any hat contract |
| `pauseNote` | v0.36 requirement A.3 — the operator's note from `POST /pause {"note": "..."}` / `ralphctl pause --note`, written beside `pausedBy`; `null` when none was given or the run is not `paused` |
| `pauseDetail` | always `null` on a v0.36 engine (a 0.35 run directory can still carry an object here, which `ralphctl status` still renders); v0.36 requirement F: a refused iteration, a rate-limit wait that would pass `rate_limit_max_wait_s` and a judging hat with no verdict no longer pause. A refusal ends the run `failed` with the refusal `ending` (fix the profile or credentials with `PUT /config/llm`, then `ralphctl resume`), the ceiling ends it `failed` with the rate-limit-ceiling `ending` (`ralphctl resume <run> --rate-limit-wait +N`),  and a judge no-verdict retries under the infra outage budget |
| `curePasses` | v0.18 requirement C.1/C.2 (#141) — per-approach cure-pass counter, `{"<approach>": <count>}`: taken when review's verdict is `rejected`, every blocking finding is `curable: true`, no finding is a criteria-tamper finding (v0.18 task 039: the engine's own `successCriteria`-authority finding is `curable: true`, but a tampered approach is never cured -- it is archived and replanned), and the approach's cure-round count is below its allowance. Cure rounds are counted per approach (v0.36 requirement C.2): this counter's entry plus `gateCurePasses`' entry for the same approach (`LoopSupervisor._cure_rounds_used`) must be below `JobConfig.cure_pass_ceiling` (job.yaml key `cure_pass_ceiling`, default **3**) plus the approach's `cureRoundTopUps` entry, so a freshly replanned approach starts at zero whatever an earlier approach spent. A same-set or superset (no-progress) rejection -- by `clause` text on an ordinary review, by `reopens` root identity on a confirmation review (`LoopSupervisor._is_confirmation_review`) -- with rounds left spends one round and cures; it never archives directly. Incrementing it routes `review -> worker` over the SAME approach with cure tasks appended (`origin: "review-cure"`) instead of replanning. An incurable finding, a criteria-tamper finding, or a spent round count takes the ordinary replan/pause edge. The run-wide total of this counter and `gateCurePasses` (`LoopSupervisor._cure_passes_for_run`) stays readable for display and gates nothing. Disk-backed and survives a resume. Absent for a run that has never taken a cure pass |
| `cureBlocking` | v0.20 requirement E.1 (#167, task 030) — companion to `curePasses`: `{"<approach>": [<clause>, ...]}`, the blocking clause set (`findings.blocking_finding_clauses`, sorted) the MOST RECENT granted cure pass for that approach recorded, written in the same status update that increments `curePasses[approach]`; it feeds the next pass's `blockingBefore` on an ORDINARY (non-confirmation) review; a CONFIRMATION review (v0.27 requirement B.4, #274, task 007) never reads this entry and tracks reopened root-finding identity from `cure-lineage.json` instead (see `curePasses`, above). Neither set refuses a cure (v0.36 requirement C.2): a later rejection that repeats or grows it spends one round and cures while the approach has rounds left. Disk-backed and survives a resume. Absent for a run that has never taken a cure pass |
| `gateCurePasses` | v0.21 requirement A.1 (#192, task 001) — the PEER VERDICT GATE's own per-approach cure-pass counter, `{"<approach>": <count>}`, kept under a separate key from `curePasses` so a cure pass the gate takes is never conflated with one review already took on the same approach: taken when the gate's own verdict is `rejected`, every blocking finding in `RunDir.verdict_gate_findings_json_file` is `curable: true`, none is a criteria-tamper finding, and the approach's cure-round count (this counter's entry plus `curePasses`' own for the same approach — `LoopSupervisor._cure_rounds_used`; v0.36 requirement C.2) is below its allowance (`JobConfig.cure_pass_ceiling`, job.yaml key `cure_pass_ceiling`, default **3**, plus the approach's `cureRoundTopUps` entry), so both channels draw on one per-approach count; incrementing it routes `verdict_gate -> cure` over the SAME approach with cure tasks appended (`origin: "review-cure"`, `state.insert_cure_tasks` — the same call review's own cure pass uses) instead of archiving the approach and replanning, or ending the run once the approach budget is spent. Disk-backed and survives a resume. Absent for a run that has never taken a gate cure pass |
| `rateLimitMaxWaitS` | the rate-limit wait ceiling, in seconds, as last set in flight by `PATCH /config/budget` `rateLimitMaxWaitS` (`ralphctl budget <run-id> --rate-limit-wait +N\|N`); absent until then, when job.yaml's `rate_limit_max_wait_s` (default 86400) is the ceiling. Written by `LoopSupervisor.set_rate_limit_max_wait`; a fresh container seeds the ceiling from `max(status.json's rateLimitMaxWaitS, job.yaml's rate_limit_max_wait_s)` (`main._seed_rate_limit_max_wait`), so it survives a resume |
| `cureRoundTopUps` | v0.36 requirement C.2 — `{"<approach>": <N>}`, the cure rounds an operator added to ONE approach's allowance through `PATCH /config/budget`'s `curePassCeiling` knob (`ralphctl budget <run-id> --cure-passes +N\|N`). Cure rounds are counted per approach: an approach's allowance is `cure_pass_ceiling` (job.yaml, default **3**) plus its entry here, and its used rounds are its `curePasses` and `gateCurePasses` entries combined, so a later approach starts back at the base. Written by `LoopSupervisor.set_cure_pass_ceiling` for the approach that is current when the knob is applied; disk-backed, absent until a top-up. |
| `cure-lineage.json` (own run-dir file, not a `status.json` key) | v0.27 requirement B.5 foundation (#274) — every call to `state.insert_cure_tasks` that inserts at least one cure task persists one appended entry (a remedy insertion whose cures sit in more than one plan phase appends one entry per donor phase instead, each with its own `planPhase`; PRD v0.43 A.6), through `state.insert_cure_tasks` itself, covering all THREE of its callers: review's own `_take_cure_pass` and the peer verdict gate's `_take_gate_cure_pass` (both granted cure passes), and `_insert_refuted_remedy_tasks` (a REFUTED-petition remedy insertion, which spends neither `curePasses` nor `gateCurePasses`) — `LoopSupervisor._is_confirmation_review` reads true off the MOST RECENT of those entries naming the approach whose `kind` is `"granted"` only, never off a `kind: "remedy"` entry alone (cure-01-01/VG-01: a remedy answers one obligation, never PRD B.1's own "at least one cure pass"). Each entry is `{"approach", "preCureHead", "findings", "recordedAt"}` on this run-scope, disk-backed ledger. `findings` is `{"<cureTaskId>": {"clause", "curedWhen"}}`, one entry per blocking finding that call inserted a cure task for, keyed by that cure task's own id; `preCureHead` is the workspace HEAD sha the call was made at (`null` for a non-git workspace). `preCureRepoHeads` (PRD v0.42 A.3, optional, additive) is `{"<checkout path relative to the workspace>": <sha or null>}` -- one entry per git checkout directly under a workspace whose root is not itself a checkout (`LoopSupervisor._workspace_repo_heads`, `null` for a checkout whose head does not resolve); absent for a single-checkout workspace (its `preCureHead` already says it) and in every run dir 0.41 wrote, which still reads unchanged. Status's `preCureHeads` reconciliation is unaffected. `planPhase` (PRD v0.37 requirement D.4, #313; only on a phased plan) names the plan phase of a phase-gate cure pass or of a petition remedy; the final review's and the final peer gate's passes carry none, and `_latest_granted_cure_pass` filters on it so a phase review reads only its own phase's passes and the final review only passes with no `planPhase`. `kind` (cure-01-01/VG-01) tags the entry `"granted"` (the default, from the first two callers) or `"remedy"` (from the third) — the ONE distinction a reader needs to tell a genuine cure pass apart from a remedy insertion that also grew this list. `state.read_cure_lineage`/`cure_lineage_path` read it back, re-read from disk on every call — a fresh `LoopSupervisor` over the same run dir (a resume) sees byte-for-byte the same record. `LoopSupervisor._is_confirmation_review`/`_confirmation_review_listed_cure_task_ids`/`_confirmation_review_context`/`_cure_pass_targeted_roots` all read the MOST RECENT `kind: "granted"` entry only, through the one shared reader `_latest_granted_cure_pass` — a remedy insertion never replaces or narrows what a confirmation review, its listed ids or its no-progress root comparison see, however many of them land after the granted pass they all still key on (that comparison is tracked only; it refuses no cure since v0.36 requirement C.2). A cure task built from a finding carrying `reopens` (the cure task id of a listed finding still open) also carries `tasks[].reopensCureTaskId` in `tasks.json`, naming the cure task it descends from (`state.cure_task_from_finding`) — see SPEC.md's tasks-fields table and its run-dir file listing. Absent for a run whose `insert_cure_tasks` has never inserted a cure task at all, on any of its three callers |
| `finalReviewPetitions` | PRD v0.42 B.1 (additive) -- `{"approach": <n>, "obligations": [...]}`: the obligation of every petition approach `n`'s final review was put (the plan was finished but for those petitioned tasks). Each stays outstanding for every later pass of that approach's final review -- a pass retried after a fault, a pass after an engine restart, an answer to its park -- while its task is still an unsettled `petitioned` task, so neither `verified` nor the all-findings-waived path concludes the run VERIFIED without its CONFIRMED/REFUTED ruling. Entries for another approach are ignored. Absent for a run never in that shape, and on a 0.41 run dir |
| `gateRejectionEnding` | v0.21 requirement A.4 (#192, task 004) — which of FOUR endings the peer verdict gate's MOST RECENT outcome was. `"no_verdict_output_truncated"` is the fourth: the gate (or the review hat) produced no verdict after every retry, so the hat is asked again under the infra outage budget (and the run ends `failed`, verdict `unreviewed`, once that budget is spent), not rejected. The other three are rejections, one of `"rejected_on_the_merits"` (no curable path existed at all — the gate's own mirror of A.3's mixed/incurable case), `"rejected_cure_taken"` (this rejection took the `gateCurePasses` cure-pass edge above), or `"rejected_cure_unavailable"` (every blocking finding WAS curable, but the current approach's shared cure rounds were already spent — the budget-exhausted case, counted per approach since v0.36 requirement C.2). Written by `LoopSupervisor._step_verdict_gate` (`_gate_rejection_ending`) on every gate rejection, before the cure/replan/tail edge that rejection takes, so it survives into whichever terminal record eventually results; `ralphctl status` renders each value with its own distinct wording (`cli.main._format_gate_rejection_ending_lines`) rather than leaving all three to read as the same `state: failed` / `verdict: unverified`, the exact ambiguity v0.20's #192 left an operator no way to resolve. A `last_cure_pass` park (v0.43 A.8) at the final peer gate clears it until that round starts (`"rejected_cure_taken"`, by the answer or the timeout) or an allowance cut to zero makes it the spent-rounds park (`"rejected_cure_unavailable"`); a waiver or replan answer leaves it absent. Disk-backed and survives a resume, overwritten by each later gate rejection. Absent for a run whose peer verdict gate has never rejected and never ended without a verdict; the no-verdict value appears without any rejection and is cleared when an unpause re-dispatches the gate |
| `rejectionSignatures` | per-approach findings-channel REJECTION signature, `{"<approach>": "<signature>"}`: the sorted, normalised blocking-clause set (`LoopSupervisor._review_rejection_signature`) of a review rejection, written the moment the rejection ladder parks it or resolves it as an unanswered park. A ruling filed against the park resolves its own `signature` from this entry; the ladder never compares it with an earlier approach's, so a repeated signature parks or cures like any other rejection. Absent for a run that has never recorded a review rejection |

A run that waits on a judge's findings records `state: "awaiting_input"`
(v0.36), never `paused`: review or the peer verdict gate rejected with an
unwaived blocking finding that is incurable, that the reviewer escalated
(`raise_operator_gate`), or that the approach's cure rounds can no longer
cure. The engine writes `state: "awaiting_input"` together with
`inputQuestion` (above) and `pauseReason` -- the park's key (review's or
the peer gate's, spelled in SPEC.md §5.2's identifier table; `inputQuestion.trigger` says which of `incurable`,
`reviewer_escalation` or `cure_rounds_spent` held the run) -- BEFORE it
waits, so a host sees the park the moment it is decided.

`state` is `paused` only because the operator paused the run (v0.36
requirement A): `POST /pause` records `state: "paused"`, `pausedBy:
"operator"` and the operator's `pauseNote` when one was given, before the loop
waits on it (see `POST /pause` below). The engine never enters `paused` itself;
every engine stop is persisted to `status.json` before the engine waits on it
(`awaiting_input`, `exhausted`, `failed`). There is no `paused` **phase**:
`phase` keeps naming the phase that ran last.
The full `status.json`
field table is SPEC §5.

`usage.byPhase` breaks the same running totals down by iteration phase
(`planning`/`worker`/`verify`/`review`), `usage.byApproach` by approach
number (as a string key, since JSON object keys are always strings), and
`usage.byTier` (task 017, #68 half 2) by the task-annotated provisioning tier
(`trivial`/`normal`/`hard`) that dispatch actually resolved for that
iteration (only ever the task-scoped hats, worker and per-task verify --
planning/reflect/the run-level review always dispatch at their own fixed
rung and are never split out here). All three are accumulated alongside the
top-level totals on every iteration through the same `_merge_usage`
accumulator (no separate pricing path), so for any token/cost field
`sum(byPhase[*][field]) == sum(byApproach[*][field]) == sum(byTier[*][field])
== usage[field]`. A phase/approach/tier only appears once at least one
iteration for it has ended. `byTier` buckets carry one extra field no other
bucket does, `iterations`: a plain per-tier count of how many iterations
landed in that bucket, never merged as a token/cost field.

`usage.byPayer` (#298, v0.32.1) groups the same totals by **who pays**: one
bucket per payer label stamped on the usage (`payer`/`basis`, below), with
the same counters and cost fields as any other bucket plus its `basis`
(`metered`, `subscription`, `chargeback`, `free`, or `mixed` once one label
was used under two bases) and `byModel`, one bucket per REQUESTED model ref
(`(default model)` when the hat named none). It is accumulated by the same
algorithm, so for every numeric field `sum(byPayer[*][field]) ==
usage[field]`, and inside each payer `sum(byModel[*][field])` equals that
payer's bucket. The labels are whatever the run's profiles declared, so a run
mixing three payers has three entries with no code change. byPhase, byApproach,
byTier and byPayer are **alternative breakdowns of the same total** -- never
add them up. A run whose job.yaml has no `billing` (every run started before
0.32.1, and `--llm none`) has no `byPayer`; a run resumed across the upgrade
has one covering only its later iterations.

The cost fields carry the same unknown/partial honesty as an individual
iteration's (`GET /iterations` below). A bucket — the top-level total *and*
every `byPhase`/`byApproach`/`byTier` entry — describes how it mixes priced and
unpriced iterations with an optional `costStatus`:

| shape | meaning |
|-------|---------|
| no `costStatus` | every iteration in the bucket was priced by the provider (or billed nothing at all): `costUSD` is the whole cost |
| `costStatus: "partial"` | the bucket mixes reported prices with billed-but-unpriced tokens: `costUSD` is the **priced subtotal**, i.e. a lower bound |
| `costStatus: "unknown"` | tokens were billed and nothing in the bucket was ever priced: there is no `costUSD` (except a literal `0` contributed by no-traffic iterations) and no meaningful cost figure |
| `costStatus: "derived"` | nothing is unknown, but part of the money came from the host-side pricing map rather than the provider: `costDerivedUSD` holds that part (see below) |

`costStatus` is monotone: once a bucket contains unpriced traffic it can never
go back to fully known, and a later priced iteration only upgrades `unknown` to
`partial`. The `sum(byPhase[*][field]) == usage[field]` invariant still holds
for every field including `costUSD`, but when a bucket is `partial`/`unknown`
that sum is a sum of priced subtotals, not of costs — which is exactly why the
marker exists rather than a silent subset total. Renderers must show
`partial`/`unknown` cost as unavailable instead of `$0.0000` — every shipped
surface (`ralphctl status`, the `ralphctl logs` iteration footer, the hub's
usage panel) does so through the single formatter
`engine/state.format_cost`, which renders `unknown` as `unavailable` and
`partial` as `$<priced subtotal>+ (partial, rest unavailable)`. The hub gets
that string server-side as `usage.costDisplay` (plus `costDisplay` on each
`byPhase`/`byApproach`/`byTier` bucket) alongside the untouched raw fields.
For a run with `byPayer` the hub also attaches `usage.payerView`
(`state.payer_view`), the server-worded payer table: `headline` (the
`spend:` line, or `null` when `byPayer` does not cover the whole token total),
`note`, `notices`, `columns` and `rows`, each row a bucket's display fields
plus `basis`, `costDisplay`, `footnote`, `listEquivalentDisplay` and its
`models` rows. The raw `byPayer` passes through untouched, and a run without it
gets no `payerView` key at all. The hub's cost dialog (`GET
/api/runs/<id>/cost`, docs/cli.md) carries the same `payerView`.

#### Derived cost (optional host-side pricing map)

When a `pricing:` map is configured (see `docs/cli.md`, and the resolved rates
in `GET /config`), a bucket or iteration whose tokens the provider quoted **no**
price for also carries `costDerivedUSD`: USD computed from that map's
per-million rates. It is a separate field on purpose — it is never added into
`costUSD`, so `costUSD` always means "money the provider itself quoted" and no
consumer can silently mix the two. `format_cost` renders derived money with a
`~` and the word `derived` (`~$0.45 derived`, or `$0.56 + ~$0.45 derived` when
both kinds are present, or `$0.56 + ~$0.45 derived, partial (rest unavailable)`
when part of the cost is still unknown). With no map configured nothing
changes: an unpriced bucket stays `unknown`.

**A `~$… derived` figure is a lower bound whenever any hat's model has no rate
entry in either table** — the operator map or the built-in AWS one
(`priceTables` above). `PricingMap.rate_for`/`rate_for` in
`engine/pricing_aws.py` return `None` for an id neither table prices at all, so
that hat's tokens contribute nothing to `costDerivedUSD`: the tokens are still
counted, the money for them is simply absent from the sum.

**The observable a reader uses to tell, in two steps.** First, per hat, in
`GET /status`'s `usage.byPhase`: a phase key IS the hat's own name
(`planning`, `worker`, `verify`, `review`, `plan_review`, `verdict_gate`,
`steer`, `router`, `resolver`, `contract`), and an uncovered hat's bucket carries token
counters with **no `costDerivedUSD` of its own** while other buckets have one —
that is the tell that always answers, because it needs no marker to be set.
When that hat's iterations also recorded their tokens as billed-but-unpriced
(`costPriced: false`, `costDerived: false` — see `GET /iterations`),
`_merge_cost_status` marks the same gap: that bucket reads `costStatus:
"unknown"` (or `"partial"`, if it did collect some money), the run total reads
`"partial"`, and `format_cost` renders `~$… derived, partial (rest
unavailable)`. The absence of that marker is **not** evidence of coverage,
which is why the bucket-level check comes first: a total can read a clean
`costStatus: "derived"` and still understate the run.

Second, per model id, to confirm *which* id is uncovered: read the hat's
resolved id (`GET /iterations/<n>`'s `modelResolved`, the pinned `model`/`models:`
entry, or `model_for(hat)`) and look it up in each table. `GET /config`'s
`pricing.models` answers directly — it is the operator map's real id→rate
object. `priceTables.tables[*].models` **cannot** answer it: that field is an
integer *count* of priced ids (`len(RATES)`, `165` for the built-in table in
this build), not a list, so the built-in table's per-model coverage is checked
against the table itself — `pricing_aws.pricing_map().rate_for("<id>")`, `None`
for an id no exact key, alias hop or wildcard covers (`openai/gpt-6-astra-pro` →
`None`; `aigw-openai/openai.gpt-5.6-sol` → a `ModelRate`). A model no table
prices means every `~$… derived` total that includes that hat's traffic
undercounts it. Real example, as read live and recorded at
`docs/prds/README.md`'s `selfdev-v020-a-commit-is-progress` row: `~$648.75
derived` understates that run because `aigw-openai/openai.gpt-6-astra`, the
model behind its `plan_review`/`verdict_gate` hats, had no rate entry in
either table at the time — and that reading was taken with the run total's own
`costStatus` reading `derived`, the clean-looking case the two steps above
exist to catch.

`deadlineAt` is `startedAt + jobTimeoutS` **plus every second this run has
spent waiting out an infra outage** (`infraWaitTotalS`, the cumulative infra
backoff wait — see the infra budgets under `GET /config`). Waiting for a
broken LLM endpoint is not work the job's timeout should pay for: each backoff
wait extends the deadline by exactly the waited time and emits a
`deadline_extended` event, so `jobTimeoutS` keeps its plain meaning (time
available to the agent) and a 4-hour gateway outage cannot silently consume
half an 8-hour job. `infraWaitTotalS` is `0` for a run that never hit an
outage and survives `ralphctl resume` (the per-process deadline does not).

Task 016: an operator `POST /pause` is credited back the same way. The time
the loop actually spends parked at the pause wait (measured at the wait site
itself, never inside the pause/resume handlers) extends `deadlineAt` and
`self.deadline` identically to an infra wait, is accumulated in
`pausedTotalS` (published beside `infraWaitTotalS`, same `0`-when-never-
paused/survives-resume shape), and emits its own `deadline_extended` event
whose `reason` reads `"operator pause"` — never `"infra wait"` — so the two
credit sources stay distinguishable in `events.jsonl`.

A rate-limit wait (`rateLimitWait`, below) is credited back the same way: the
seconds actually waited extend `deadlineAt`, accumulate in
`rateLimitWaitTotalS` (separate from `infraWaitTotalS`; survives `ralphctl
resume`; absent until the first wait) and emit a `deadline_extended` event
whose `reason` reads `"rate limit wait"`.

#### `approach` and `maxApproaches`

`approach` is the current approach number (1-based) and `maxApproaches` its
denominator — the run's `max_approaches` budget, the same number `GET /config`
reports as `budgets.maxApproaches`. It is written by the engine with the very
first `status.json` write (state `starting`), so every surface can render
`approach 2/3` from one status read and no consumer has to make a second call
to `/config` to find the denominator. Both numbers survive to the terminal
snapshot, so a finished run still says which approach it ended on and out of
how many it was allowed.

A run dir written by a pre-v0.6 engine has no `maxApproaches` in its
`status.json`; `GET /status` then reports it as an explicit `null` (never a
missing key), which means *no denominator is known* — renderers show a bare
`2` rather than inventing `2/?`. `approach` itself is absent/null until the
loop starts, in which case there is nothing to render at all.

#### `model` and `modelRaw`

The model this run is actually talking to, as **pi resolved it** — not the ref
the operator asked for. pi reports the model it used on every assistant message
(a `provider` plus a provider-side `model` id), and the engine records both
halves of that through one helper (`ralphd.engine.state.model_ids`):

| field | meaning |
|-------|---------|
| `model` | the pi-style `provider/model` ref — the same string `--model` takes, and the string the pricing tables match against |
| `modelRaw` | the provider-side (gateway) id, populated **only** when it differs from `model`, i.e. when the provider prefix was added; `null` otherwise, so one string is never presented twice as two facts |

Why it is the *observed* id and not the configured one: when the operator pins
nothing, `job.yaml`'s `model` is `null` and pi picks its own default — the case
where run state used to report `model: null` while every message on the wire
named a concrete id, leaving "why is this route unpriced" unanswerable from run
state (#14). Both fields are `null` until an iteration observes a model, and an
iteration that observes none (an instant startup failure, an in-band error with
zero traffic) never overwrites an id already recorded. A pre-v0.6 run dir has
neither key; `GET /status` reports explicit `null`s, never a missing key and
never the live config's ref guessed in.

The value is the **latest** observation, which is what "which model is this run
using" means for a run whose hats may use different models (the per-hat
`models`/`model_overrides` table).
Per-iteration ids stay in `iterations/NNNN/meta.json`, where `model` is the ref
that was requested (possibly `null`) and `modelResolved`/`modelRaw` are what
actually answered.

#### `image` and the job-image record

Which job image this run is running — and, `imageId`, exactly *which* image that
reference resolved to. A process inside a container cannot see the image it was
created from (nothing in `/proc` names it, and the docker socket is not there
unless the operator mounted it), so this is the **host's record**: `ralphctl
start`/`resume` write it into the run dir's `host.json` and the engine reads it
back per request (a `resume` rewrites it, so it is never cached at startup).

| field | meaning |
|-------|---------|
| `image` | the reference the container was started with (`ralphd:<hash>`, `ralphd-derived:<hash>`, or whatever was pinned) |
| `imageId` | the daemon's content id for the image the container **actually got**, observed from the container itself rather than assumed from the reference — so a pinned tag the daemon pulled, or a tag that moves tomorrow, is still identified |
| `imageSource` | how the reference was arrived at: `pinned` (`--image`/`RALPHD_IMAGE`/template/registry), `cached` or `built` (a content-hashed tag looked up or built), `unhashable` (no source tree to hash), `recorded` (a `resume` reproducing what run state recorded), `default` (a pre-v0.6 run dir that recorded neither an image nor a recipe) |
| `imageHash` | the content hash the image was tagged by; `null` whenever the reference was not derived from content, which means *staleness is unknowable* rather than *up to date* |
| `imageBase` | the base image this one was derived from, for a derived image; `null` for the default image or a pin |
| `imageDockerfile` | the operator Dockerfile that base was built from (`--dockerfile`), when there was one |

All six are explicit `null`s for a run dir whose `host.json` records nothing
(pre-v0.6, or a `host.json` written before the container's id could be
observed) — absence is never a third case. `ralphctl status` renders the pair as
`image: ralphd:9f2c1a4b7d80  (id 0f1e2d3c4b5a)`. This record is for display:
the job can write `host.json`, so `ralphctl resume` never takes the image from
it. It takes the image from the run's launch record in the config directory
(`launch.json`), which holds the same fields, so a resume continues on the image
the run started on instead of silently swapping the engine mid-run (see
docs/cli.md).

#### `health` and `infraWait`

`state`'s values are
`starting|running|paused|awaiting_input|finishing|exhausted|succeeded|failed|aborted` (task 012, #56,
adds `finishing`; task 036, #142, adds `paused`, which since v0.36
requirement A is the operator's alone (`pausedBy: "operator"`); v0.36 adds
`awaiting_input` for a judge's findings question (`inputQuestion`);
v0.36 requirement G adds `exhausted` — the iteration, wall-clock or approach
budget spent without an operator abort, `verdict: null`, resume-eligible and
never a member of the terminal set; `exhaustedBudget` names which budget ran out;
v0.39, #321, adds a spent spend cap as one more cause, named
`spend:<hat>`, `spend:<provider>`, `spend:total`, `spend:<hat>:approach` or `spend:<provider>:approach`)
— there is **no** `degraded` state value, because that would break every consumer's
terminal-state logic (`ralphctl watch` included). A run that is sitting out an
infra outage says so with two dedicated fields instead:

| field | meaning |
|-------|---------|
| `health` | `"ok"` normally; `"degraded"` from the first infra-classified failure of an outage episode until an iteration reaches the model again (or the run ends on the outage) |
| `infraWait` | `null` whenever the run is not actually in a backoff wait; otherwise the object below |

```json
"health": "degraded",
"infraWait": {
  "since": "2026-08-18T09:14:02Z", "attempt": 4,
  "error": "getaddrinfo EAI_AGAIN aigw…", "phase": "worker",
  "nextAttemptAt": "2026-08-18T09:15:02Z",
  "waitedS": 52, "budgetS": 14400, "remainingS": 14348
}
```

`waitedS`/`budgetS`/`remainingS` are this episode's cumulative backoff wait,
the `infraOutageBudgetS` it is spent against, and what is left of it (see the
infra budgets under `GET /config`). `infraWait` goes back to `null` when the
wait ends and the next attempt starts, while `health` stays `"degraded"` until
an iteration actually reaches the model — a run between two backoffs has not
recovered yet. Both are also emitted as events (`infra_wait` /
`infra_recovered`), so the whole episode is visible in the event stream
`ralphctl watch` follows and not only to a client polling `/status` at the
right moment. Surfaced by `ralphctl status`'s `degraded:` line and the hub
run-detail card. A wait can be cut short with `POST /retry`. The whole model
(fault taxonomy, outage budget, deadline extension, retry-now, the
instant-failure fail-fast carve-out) is described in `docs/architecture.md`
§10 “Resilience: transient endpoint outages”.

#### `rateLimitWait`

A `claude-code` iteration the provider rate-limited (`faultClass:
"rate_limit"`) is not an outage: `health` stays `"ok"` and `infraWait` stays
`null`. The loop waits for the window to reset and re-runs the same work, and
publishes the wait in its own field, `null` whenever no such wait is in
progress:

```json
"rateLimitWait": {
  "type": "five_hour",                    // the provider's rateLimitType (null if not reported)
  "resetsAt": "2026-10-02T15:00:00Z",     // when the window resets (or the 15-minute re-probe)
  "since": "2026-10-02T14:12:40Z"         // when the wait started
}
```

The wait lasts until `resetsAt` plus 0–60 s of jitter, does not consume an
iteration (the attempt is refunded under `iterationsRefunded.infra`) and does
not touch the outage budget. It is surfaced by `ralphctl status` and `ralphctl
fault` as `waiting:   rate limit (<type>) until <local time>`, and by the hub
run-detail card with a "retry now" button. `POST /retry` wakes it.

#### `reflect`

Absent from `status.json` (and `null` in `GET /status`) unless the run was
started with `reflect: true` and the post-terminal reflect iteration has
finished. Then:

```json
"reflect": {"ok": false, "error": "Connection error.",
            "errorClass": "fatal", "endedAt": "2026-08-18T09:31:20Z"}
```

`ok: true` means `artifacts/reflection/report.md` exists; otherwise `error`
carries the agent's error text (or `the reflect iteration wrote no
artifacts/reflection/report.md` when it exited cleanly having written
nothing) and `artifacts/reflection/FAILED.md` names the same error on disk.
`errorClass` (present only on a failure) is one of two spellings that are
deliberately never the same word (task 014, #87): `"degraded"` when the
iteration ran to a clean exit but left no valid deliverable (no report, an
unparseable/invalid contract, or a contract disclaiming `report_written`) --
issue #87's own incident, a deadline-fired reflect returning an unparseable
contract payload -- and `"fatal"` when the iteration itself never produced a
trustworthy attempt (never ran to completion, interrupted, timed out, an
in-band error, a nonzero exit). Neither class changes `state`/`verdict`/
`reason` below: no reflect failure of either class can fail a run, by
construction (`_finish()`/`_promote_finishing_state()`, `loop.py`) --
`"fatal"` is reserved so a future change that ever wants a reflect failure to
be able to fail a run cannot do so by quietly reusing `"degraded"`.
A successful attempt **removes** any `FAILED.md` an earlier attempt (of an
earlier episode) left behind, emitting `reflect_tombstone_cleared`, so a
fail → resume → succeed run never advertises a reflection failure it does not
have — and `artifacts ls` stops offering the `reflect-failed` alias with it.
A failed reflection **never** changes the run's `state`, `verdict` or
`reason` — the job is already over when reflect runs. Surfaced by
`ralphctl status` and the hub run-detail card, and emitted as a
`reflect_done` event.

A third shape says the phase produced **no verdict at all**, and that this was
the engine's own doing: a `SIGTERM`/`SIGINT` reached the engine (`ralphctl
stop`, a raw `docker stop`, the container runtime taking the host down), so the
child killer has already fired and `SIGKILL` is on its way.

```json
"reflect": {"ok": null, "attempted": false, "error": null,
            "skipped": "signal 15 ended the engine before the reflect phase could start, so no reflect iteration was attempted",
            "endedAt": "2026-08-22T09:31:20Z"}
```

No iteration is spawned and **no `artifacts/reflection/FAILED.md` is written** —
the tombstone means "the reflection was tried and failed", which here is false.
An earlier attempt's tombstone is equally left alone on this path: the signal
does not make that failure untrue, and only a report contradicts it.
`attempted: true` with the same `ok: null` is the narrower case where the signal
arrived *during* the attempt, so what the iteration returned describes the
teardown rather than the reflection. `ok: null` keeps every consumer that gates
on `ok === false` (this CLI, the hub) from reporting a failure that did not
happen; both cases emit a `reflect_skipped` event and print their own
`reflection: not attempted (…)` / `not completed (…)` line in `ralphctl status`.

A run with `spend_caps` (#321) records the same shape when a spend cap withheld
or cut the reflection: `attempted: false` when a spent cap on `reflect` or
`total` refused the dispatch, `attempted: true` when a live spend interrupt
stopped the attempt (also when the runner reported that attempt's cost with no
token counts: a spend cut is never treated as an infra fault and retried), with `skipped` naming the cap (e.g. `the spend:total spend
cap was reached during the reflect iteration, ...`). Neither writes
`FAILED.md`. A reflection attempt that failed on its own (an outage whose
retry, or a malformed payload whose contract re-ask, a spent cap refused) keeps
its ordinary `ok: false` record and tombstone. Either way the cap's action then
decides the run (`exhausted`, or archive and replan).

#### `termination`

Absent from `status.json` (and `null` in `GET /status`) unless something told
this run to stop. Then it says **which class** of termination it was:

```json
"termination": {
  "class": "self-inflicted", "action": "abort", "signal": "15",
  "at": "2026-08-18T09:31:20Z",
  "reason": "self-inflicted termination: signal 15 ended the engine with no operator abort recorded, ...",
  "evidence": {"iteration": 37, "tool": "bash",
               "args": "{\"command\": \"pkill -f ralphd-engine\"}",
               "transcript": "iterations/0037/output.jsonl"}
}
```

`class` is `"operator"` when the abort was asked for through `POST /abort`
(which is what `ralphctl abort`, `ralphctl stop` and the hub's abort button all
do), and `"self-inflicted"` when a `SIGTERM`/`SIGINT` reached the engine with no
such request behind it — an iteration killing its own supervisor from inside the
container being the case this exists for. A process cannot see who signalled it,
so the class is decided by *attribution*: an abort somebody claimed versus a
signal nobody did. `signal` is the signal number as a string, or `null` for an
abort that arrived through the API.

`evidence` is the last tool call the run's transcripts recorded before the
signal, read back out of `iterations/NNNN/output.jsonl` — `null` when there is
none (killed before its first tool call) and, for an operator abort, nothing
worth showing. Arguments are truncated and pass through the same secret
scrubbing as `events.jsonl`.

The class is load-bearing rather than cosmetic: host-side auto-resume refuses to
resurrect an **operator**-class termination (`ralphctl doctor --fix`, see
[cli.md](cli.md)) and resumes a self-inflicted one like any other crashed
container. A known limit: after an orderly shutdown the record of a signal nobody
claimed says `"operator"`, because the API server raises the signal a second time;
`reason` still begins `self-inflicted termination:`, and the run is not
auto-resumed. The same record, with the same fields, is written into the run dir as
`operator-termination.json` before the loop unwinds, so a container that dies
mid-abort still leaves the class on disk; a marker with no `class` field (any
run dir written before v0.7) reads as `operator`. `ralphctl status` prints a
`termination:` line for the self-inflicted class only.

`termination` describes the CURRENT episode only (task 005, #173): a resume
that opens a fresh episode folds the superseded episode's `termination` (if
any) into the `previousEndings` entry that already carries its `endedAt`/
`reason`/`verdict`, archives `operator-termination.json`, when it is still there
(`ralphctl resume` removes it once the new container runs), out of the run dir
root into `previous-endings/NN-operator-termination.json`, and REMOVES the
top-level key (not `termination: null` — presence is how a consumer asks
"was this run told to stop?") — so a run stopped two episodes ago and since
resumed into a clean success carries no `termination` key at all, rather than
reading as an aborted run.

### `GET /tasks`
Full `tasks.json`, plus the same `tasksStale`/`tasksSource` pair `GET /status`
carries and the derived `taskFailureKinds` map (both appended after the file's
own keys, so a plan key of any of those names cannot forge them).

#### Blocked and settled dependencies (`taskBlockedBy`, `taskSettledPetitioned`)

`taskBlockedBy` maps a pending task's id to the dead (`failed`/`skipped`) or
held (`petitioned`) tasks it waits on, and is absent when nothing is blocked.
Since v0.38 (#306, #320) a **settled** `petitioned` task is never named in it.
A petitioned task is settled when an applied operator waiver covers it (a
task-level `ralphctl amend <run> <task> --waive` that is not pinned to another
approach, or a clause waiver whose clause matches its petition's obligation) or
a CONFIRMED adjudication names that obligation. The endpoint judges approach
pins against the run's current approach (status.json's `approach`) and lists
the settled ids, sorted, as `taskSettledPetitioned`. That field is absent when
none are settled. `ralphctl tasks` and the hub apply the same rule when they
read the run dir directly.

#### Both meanings of a `failed` task (`taskFailureKinds`, task 025, issue #33)

`failed` means either *a verifier judged this requirement unmet* or *the engine
spent this task's validation rounds*, told apart by the `failureKind` label on
the record (SPEC §5.3). Both endpoints publish which, without inventing a sixth
status:

| field | endpoint | shape |
|---|---|---|
| `taskFailureKinds` | `GET /tasks` | `{"014": "validation-exhausted"}` — one entry per failed task, **absent entirely** when nothing failed (for a derived map, empty and absent state the same fact) |
| `tasks.failedValidationExhausted` / `tasks.failedRequirementUnmet` | `GET /status` | the same answer in aggregate, present only for the kinds actually in the plan |

The kind counts are **sub-counts of `failed`**, not statuses: the status keys
still sum to `total` and the two kind keys sum to `failed`, so a consumer can
keep tallying exactly as before. Both are **derived** through
`ralphd.engine.state.task_failure_kind`, so a `tasks.json` written before v0.7
(no `failureKind` key at all) answers too — at or past three recorded
`validationAttempts` it reads as `validation-exhausted`, otherwise as
`requirement-unmet` — and an unrecognised label can never produce a third
meaning.

#### Stale task reads (`tasksStale`/`tasksSource`)

The engine is the only writer of the plan: `RunDir.write_tasks` replaces the
protected authoritative record (SPEC.md §5.1.1) and then the run dir's
`tasks.json` view, each atomically (a temp file renamed into place). Both
endpoints read the protected record, never the view, through the one hardened
reader (`ralphd.engine.state.read_tasks_doc`, see docs/architecture.md §3). A
file that will not parse -- a run dir from before the engine owned the plan, a
damaged disk, a hand-edited view on the host-side readers -- yields the **last
payload that did parse**, so the `/tasks` list and the `/status` `tasks`
counts never collapse to empty/`total: 0` for a file that exists and
previously parsed. An edit of the view changes nothing the engine reads: the
next plan write reports it as `plan.external_edit_refused` and restores the
view, and the supported ways to change the plan are `ralphctl steer` and
`ralphctl amend --reopen`. These two fields say which read happened:

| `tasksSource` | `tasksStale` | meaning |
|---|---|---|
| `absent` | `false` | no `tasks.json` yet — the empty plan is the truth |
| `file` | `false` | parsed off disk (an empty `tasks` list here is also the truth) |
| `last-good` | `true` | unparseable right now; the previous payload is being served |
| `unreadable` | `true` | unparseable and no last-good exists — `total: 0` here is ignorance, not a plan with no tasks, and renderers must label it rather than print `0` |

`tasksStale` is always present (`false` on the happy path), so its absence only
ever means "written by a pre-0.6 engine", never "fresh". The counts stay pure
counts — the flag is deliberately a sibling of `tasks`, not a key inside it, so
summarisers that iterate the counts (`ralphctl status`) cannot mistake it for a
task status.

### `GET /prd`
`text/markdown` — the PRD in effect (composite PRD when approach ≥ 2).
`GET /prd?original=true` returns the original regardless. `404` when the run
dir holds no PRD at all. Which file that is (`composite-prd.md` when present,
else `prd.md`) is decided by one shared helper,
`ralphd.engine.state.prd_path`, which the hub's host-side on-disk fallback
(`GET /api/runs/<id>/prd`, behind the run-detail **view PRD** dialog — see
docs/cli.md) uses too, so a live and an on-disk read of the same run dir can
never disagree about which text is "the PRD".

### `GET /notes`
`text/markdown` — current `notes.md` handoff notes.

### `GET /tasks/{task_id}/status-ruling`
Read-only (an observation route): would an operator status ruling for this
task be refused right now? Query: `status` (required, an operator-ruleable
status, else `422`) and `reason` (optional, the justification a `failed ->
skipped` ruling needs). The engine reads its own authoritative record and asks
the same `state.task_status_change_refusal` it applies a recorded ruling with,
so the answer is the engine's own: `{"taskId", "status", "authoritative",
"found", "current", "allowed", "reason"}`, where `authoritative` is `true` (the
record was read current, or no record exists yet), `found` says whether the
record holds the id, `current` is the task's `status` value verbatim, and
`reason` is `""` when allowed and the refusal's text otherwise. An id the record
does not hold answers `200` with `found: false` and `current: null`; a task
whose `status` is `null` (or any other non-string) answers `found: true`,
`allowed: false` and `reason: "illegal transition"`, exactly as the applier
refuses it. When the engine cannot read its own record current (it does not
parse, is not UTF-8 text, is not a record object with a task list, or cannot be
read; including when only a last-good copy of an earlier read is available) the
route answers `503` (`task record unreadable`) instead of deciding from stale
or missing data. It writes nothing and emits nothing, not even the task
reader's `.tasks-last-good.json` cache. `ralphctl amend --status` calls it when
the host cannot read `record/` (docs/cli.md).

### `GET /iterations`
Array of every iteration's `meta.json` (number, phase, approach, model, timestamps,
exit code, sentinel seen, token usage, steering delivered/consumed).

`steeringDelivered` names the steering files this iteration's prompt carried;
`steeringConsumed` names the ones its outcome actually marked applied. They are
equal for a clean iteration and `steeringConsumed` is empty for one that failed,
was interrupted or timed out — those notes stay pending for the next actionable
iteration (issue #34: consumption is earned by a finished iteration, not by
delivery, so a note is never recorded as applied when nothing acted on it).

Each entry carries three model fields, which answer different questions:
`model` is the ref the engine *requested* (`null` when nothing was pinned and pi
chose), while `modelResolved` and `modelRaw` are what pi reported actually
answering — see `model`/`modelRaw` under `GET /status` above.

Each finished iteration also carries `faultClass` — the engine's own fault verdict
for that iteration (`src/ralphd/engine/faults.py:classify_fault`), the same verdict
the infra-retry wrapper acts on:

| `faultClass` | meaning |
|--------------|---------|
| `null` | not a failure: clean exit, no error recorded, not interrupted/timed out |
| `"infra"` | the LLM endpoint/provider/network broke (no traffic within the startup window, a recognized infra error signature, or a bare `aborted` with a clean exit and no abort recorded for the run, at any duration — a stream the provider hung up on) — the attempt is retried and refunded, never charged to the iteration budget |
| `"work"` | the agent really ran (LLM traffic observed) and then failed on its own — including a bare `aborted` that arrived more than two minutes in, which is no longer distinguishable from an agent that worked and then aborted — or an abort/interrupt was recorded for the run — an operator's, or the engine giving up on its own — which is never retried as an outage (the *explanation* surfaces name which of the two only when it can be established; the class cannot tell them apart, issue #49) |
| `"signal"` | the agent reached the model and was then ended by a signal, with no abort recorded for this run (an OOM kill, a stray `pkill`, a `docker stop` of its process group) — it was terminated before it could fail, so it is neither the agent's work failure nor an endpoint outage, and it is **not** retried (a signal usually means something outside the run wants it to stop) |
| `"rate_limit"` | the provider reported its rate-limit window exhausted, in structured form (a `claude-code` iteration only: a fresh rate-limit report with `status: "rejected"`, an error type `rate_limit`, or HTTP 429 with a rate-limit type) — the attempt is refunded, the loop waits for the window to reset (`rateLimitWait` under `GET /status`) and re-runs the same work. A pi text `429` stays `"infra"` |
| `"refused"` | the provider refused the call in a way waiting does not fix, from either harness: an HTTP 400, 401, 403 or 404 whose error names `invalid_request_error`, `authentication_error`/`authentication_failed`, `permission_error`, `not_found_error` (or, from the `claude-code` harness's structured status only, `model_not_found`) or the subscription's "Third-party apps now draw from your extra usage" refusal; or the `claude-code` harness refusing to start (`claude_code_version_too_old`, `claude_code_cli_not_found`, `claude_code_runs_as_root`), or the `codex` harness refusing to start (`codex_gateway_not_configured`: the profile exposes no OpenAI gateway to route through; `codex_version_too_old`: the Codex CLI is older than the minimum, or its version cannot be read; `codex_cli_not_found`). A hat routed to a model or profile its harness cannot run is refused the same way, before iteration 1: a `claude-code` hat whose model is neither `anthropic/*` nor a key of the profile's `anthropic_compatible` `models` (or is such a key whose block's endpoint or token variable is unset, `claude_code_endpoint_not_configured`), or a `codex` hat whose model is not an OpenAI-family route (`hat 'X' runs on the codex harness but is configured with model 'M', whose provider 'P' is not an OpenAI-family route; the codex harness only serves OpenAI-family models`), ends the engine with the engine's own reason on stderr and in a `log` event, and no iteration runs. A 429 or a 5xx is never `"refused"`. The attempt is refunded and **not** retried, the outage budget is untouched, and the run ends `failed` with the refusal `ending` (under `GET /status`), its `reason` naming `PUT /config/llm`; fix the profile or credentials, then `ralphctl resume` re-runs the same work |
| `"output_truncated"` | the iteration's final assistant message ended `stopReason: "length"` (or a `claude-code` `max_tokens`) with no text: the provider cut the reply off at its output-token limit. Not a work failure, and no retry or refund of its own; `meta.json` also carries `outputTruncated: true` |

When the runner reported structured provider evidence, `meta.json` also
carries it: `rateLimit` (the last rate-limit report: `status`, `resetsAt`,
`rateLimitType`, `unifiedWindows`, …) with `rateLimitFresh` (whether it arrived
during this iteration), `httpStatus` and `errorType`. Each is absent when not
reported.

The field is absent only while an iteration is still in flight (before its
`endedAt` is written). The signature families behind `"infra"`, and the
`aborted`/operator-abort carve-out, are documented in
`docs/architecture.md` §10.1.

An iteration that the *engine* could not carry out is still one of these
records, not a missing one: whatever the agent subprocess or its event pump
throws is caught at the loop's iteration containment boundary and written out as
an ordinary failed iteration whose `error` starts `engine iteration failure:`
(with `exitCode: null`), so it has an `endedAt`, a `faultClass` and its usage
like any other. A timed-out iteration is the same story with `timedOut: true`:
it costs one iteration and never the run (issue #28, `docs/architecture.md`
§9).

An iteration's `usage` records cost only when the provider actually quoted a
price. `usage.costPriced` is the marker:

| shape | meaning |
|-------|---------|
| `costUSD: 0.42`, `costPriced: true` | provider-reported price |
| no `costUSD`, `costPriced: false` | tokens were billed and **no** price was reported — cost is *unknown*, not $0 |
| `costUSD` present, `costPriced: false` | mixed: the value is the priced subtotal only, so treat it as partial |
| `costUSD: 0`, no `costPriced` | nothing was billed at all (e.g. pi's zero-filled `usage` on an in-band error) |
| no `costUSD`, `costPriced: false`, `costZeroQuoted: true` | the provider quoted **exactly 0** for billable tokens — an *implausible zero*, treated as unknown (v0.6, see below) |
| `costUSD: 0.0`, `costFree: true`, `costBasis: "subscription"`, `listEquivalentUSD: 0.40` | a `claude-code` iteration on the subscription route: billed nothing, with the SDK's list price kept apart and never added to `costUSD`; buckets add `costBasis` (`subscription` or `mixed`) and sum `listEquivalentUSD`. A `claude-code` hat on a model the profile's `anthropic_compatible` block maps (E.6) is `costBasis: "metered"` instead: `costUSD` from the operator's `pricing:` rate for the ralphd ref, else unpriced, and the SDK's list price is in no field |
| `costUSD: 0.0`, `costPriced: true`, `costFree: true` | the route is **declared** free in `pricing.free`, so this $0 is real and renders `$0.00` |
| `costDerivedUSD: 0.31`, `costDerived: true` | every unpriced message was covered by the host-side pricing map — cost is *derived*, and kept out of `costUSD` |
| `costDerived: false` | at least one unpriced message had no rate in the map (or no map is configured), so part of the cost stays unknown |
| `payer: "AIGW gateway"`, `basis: "chargeback"` | #298: who pays, stamped from job.yaml's `billing` at call time (also on router and contract usage). A `metered`/`chargeback` stamp only labels the usage; both keys are absent for a run without `billing` |
| `basis: "subscription"`, `costUSD: 0.0`, `costFree: true`, `listEquivalentQuotedUSD: 0.25`, `listEquivalentDerivedUSD: 0.75`, `listEquivalentUSD: 1.0` | a `pi` route stamped `subscription` (or `free`, which sets no `costBasis`): the runner's quoted and derived money is relocated, never dropped, and summed into `listEquivalentUSD`; `costPriced`/`costDerived`/`costZeroQuoted` are renamed `listEquivalentPriced`/`listEquivalentDerived`/`listEquivalentZeroQuoted` with their values kept |
| `listEquivalentUnpricedTokens: 150` | zero-priced tokens nothing could list-price (the whole iteration's total, so an upper bound). The cost renders `$0.0000 (list-equivalent unavailable)`, never a silent `$0`; a bucket's list-equivalent renders `$X+ (partial, rest unavailable)` -- what a `claude-code` iteration interrupted before the SDK's list price looks like |

How a run total / `byPhase` / `byApproach` bucket summarises a mix of priced and
unpriced iterations is the `costStatus` contract under `GET /status` above.

#### Implausible zero quotes (v0.6)

A quoted cost of **exactly 0 alongside non-zero billable tokens** is not a
price: pi zero-fills its `cost` block when the resolved model definition
carries no rates, so a gateway can report `costUSD: 0` for half a million
tokens. Such a
zero is classified `unknown` on every surface — never `costPriced: true`, never
rendered `$0.00` — and is derivable from the host-side pricing map exactly like
an absent price.

The classification is applied **on read** as well as on write, so a run dir
written by a pre-v0.6 engine (an `int` `0` with no `costStatus`) is reported
honestly by `GET /status`, `GET /iterations/{n}`, `ralphctl status` and the hub.

Two zeros stay real, and neither is inferred from the zero itself: nothing was
billed (the sentinel row above), or the operator **declared** the route free in
`pricing.free` (`costFree: true`, carried into the run/`byPhase`/`byApproach`
rollups so a reader cannot mistake it for the anomaly).

The log warning for the anomaly is given only when the call's effective billing
basis is not `subscription`: a $0 quote on a subscription route is its expected
price. The warning is the only thing that changes; the recorded usage is the
same under every basis.

### `GET /iterations/{n}`
One iteration's `meta.json`. Besides the model and harness it carries `thinking` or `effort`, the level the dispatch handed the harness; each key is written only when the hat's bundle carries that setting, so both are absent for a hat with neither. The iteration-detail payload behind `ralphctl iteration --json` and the hub dialog adds `thinkingDisplay` (`thinking: <level>`, `effort: <level>`, or the empty string).

The hub's run-detail iteration rows and its `GET /api/runs/<id>/iterations/<n>` payload carry `routerCallIndex`, the 1-based `index` of the router call (`GET /api/runs/<id>/router`) that selected the iteration's task, taken from the `iteration` field of the `task_selection` `router.decision` event; the key is absent on an iteration the router did not select for and on every iteration of a run whose events carry no `iteration`.

A slot can have been attempted twice: an engine killed mid-iteration leaves its
directory with no `endedAt`, and the resumed engine reuses that number. The dead
attempt is not overwritten — its `prompt.md`, transcript and partial `meta.json`
are moved to `iterations/{n}/attempts/NN/` first (one `iteration.attempt_archived`
event, oldest attempt `01`), so this route always returns the *newest* attempt
while the crashed one stays readable on disk. The iteration-detail payload behind
`ralphctl iteration --json` and the hub dialog counts them as `archivedAttempts`
(`0` for the normal single-attempt slot); nothing counts an archived attempt as an
iteration of its own, so `iterationsUsed` and the transcript merge are unaffected.

### `GET /iterations/{n}/output`
`application/x-ndjson` — the full agent transcript for iteration *n*. Supports
`?tail=<lines>`. For the in-flight iteration, `?follow=true` streams new lines until
the iteration ends (chunked).

### `GET /logs`
`application/x-ndjson` — the **whole-job log**: every iteration's transcript
merged in order, with a synthetic boundary line injected between iterations:

```json
{"type":"ralphd.iteration","number":7,"phase":"worker","event":"start",
 "model":"...","approach":1}
```

(and a matching `"event":"end"` line carrying exit code, sentinels, error, usage).
All other lines are pi transcript lines passed through as-is, except that any
known secret value (LLM env vars, placed creds file values) is mechanically
scrubbed and replaced with `[REDACTED:<source>]` as a defense-in-depth layer
on top of the same scrubbing already applied when `output.jsonl`/`events.jsonl`
were written (see `docs/architecture.md`'s "Security: mechanical secret
redaction" section).

Query params: `?tail=<lines>` bounds the initial backlog (counted over transcript
lines, boundaries not counted); `?follow=true` keeps streaming **across iteration
boundaries** until the job reaches a terminal state (then closes). `tail` and
`follow` combine (tail backlog, then live). This endpoint serves raw NDJSON only —
pretty rendering is `ralphctl logs`' job.

### `GET /events`
`text/event-stream` (SSE). Replays from `?since=<eventId>` (default: live only),
then follows. When the engine process's job ends in the `exhausted` hold (resumable, so no client treats it as terminal, and the process exits at once) the stream ends after the last event instead of idling on keepalives, so an open reader never holds the shutdown up. Event types:

| type | payload highlights |
|------|--------------------|
| `state` | lifecycle transition: `state` is `running` (emitted by every engine process as it starts the job loop, resume included -- except a process that resumes a run dir already recorded `finishing`, task 012/#56 below, which has no job loop left to start and promotes straight to the terminal event), `finishing` (task 012, #56: the verdict is settled but the post-terminal `reflect` iteration has not run yet -- see status.json's `pendingTerminalState`), the non-terminal `exhausted` hold (v0.36 requirement G: a spent budget froze the run on the spot, `verdict: null`, resume-eligible, skips the `finishing`/reflect dance entirely; the event carries `exhaustedBudget`) or the terminal `succeeded`/`failed`/`aborted`; the startup event also carries `resumed` (`true` when this process picked up a run dir that already held recorded work) |
| `run.fault` | v0.41 requirement H.3: the protected task record could not be written even after the engine re-asserted the record directory's owner and mode and retried once, or engine startup could not migrate the authoritative record into an empty record mount, or could not re-assert (or even inspect) the record directory's owner and mode with or without a mount (startup then ends before any hat runs, with both copies left as they were): `faultClass` (`record_write`), `reason`, `path`. The run then ends `aborted` and `status.json` carries the same `faultClass` and `reason`; it is an infrastructure fault and `ralphctl resume` continues it |
| `siblings.reaped` | v0.38 requirement E.1 (#319): the run reached a terminal state (`succeeded`, `failed`, `aborted`, `exhausted`) with docker access, and the engine removed the containers labelled both `ralphd.run=<run>` and `ralphd.role=sibling` (under the run's label prefix), except those labelled `ralphd.reap=no`: `state`, `count` (removed), `errors` (container id -> reason for each one it could not remove; `error` too when the listing failed). Best effort; never emitted by a run without docker access |
| `phase` | phase entered (planning/worker/verify/review), approach number |
| `iteration.start` / `iteration.end` | number, phase, model / exit, sentinel, error, `faultClass` (`null` \| `"infra"` \| `"work"` \| `"signal"` \| `"rate_limit"` \| `"refused"` \| `"output_truncated"`, identical to the iteration's `meta.json` — see `GET /iterations`) |
| `iteration.attempt_archived` | a reused iteration number's earlier, crashed attempt was archived before the new one wrote: `number`, `attempt` (`1` for the oldest), `path` (`iterations/NNNN/attempts/NN`), `files` |
| `task` | task id + old/new status (+ `approach`, the approach that recorded the move; absent in older run dirs) — emitted live while a worker iteration is still running (polled every ~0.25s against `tasks.json`), not only after the iteration ends, so `pending -> in-progress` is observable in real time |
| `steering.received` / `steering.consumed` | steering file name; `steering.received` also carries `principal` when the request named one; `steering.consumed` also carries the `iteration` and is emitted only after that iteration finished cleanly (never twice for the same file) |
| `signal` | COMPLETE / VERIFIED / task-verified detected |
| `api.request` | a mutating request with [`X-Ralphd-Correlation-Id`](#request-headers) was answered: `method`, `route` (the route's template, such as `/tasks/{task_id}/undefer`, never the path or a body), `status`, `correlationId`, and `principal` when that header was given. Any event a request's own handler writes carries the same `correlationId`; an event without one is uncorrelated |
| `log` | engine-level notices (timeouts, retries, failures) |
| `docker_access.labels` | written once at startup by an engine that runs the docker labelling proxy (SPEC.md §13.2): `mode` (`enforced` \| `unprotected`), `labelPrefix`, `reap` (`docker_reap`). A run with docker access and no such event has no proxy: its labels are only what the prompt asked for |
| `docker_proxy.unlabelled` | the docker labelling proxy passed on a create it did not label, or a mount of the docker socket that it left as sent (`docker_reap` `caller`): `route` (without version, query or a service's id), and `reason: "socket_mount"` for the mount. Never a request's body or a label's value |
| `docker_proxy.restarted` | the docker labelling proxy died and the engine started another on the same listening socket: `exitStatus` (negative: the signal). A running container's mount of the socket survives this. It does not survive a new engine (a `resume`): recreate such a container (SPEC.md §13.2) |
| `infra_retry` | an infra-classified attempt is being retried: phase, attempt, error, `backoffS` (`null` when giving up), `waitedS`, `budgetS` |
| `infra_wait` | a backoff wait started: the full `infraWait` payload (`since`, `attempt`, `error`, `phase`, `nextAttemptAt`, `waitedS`, `budgetS`, `remainingS`) plus `backoffS`; the run is now `health: "degraded"` |
| `infra_recovered` | an iteration reached the model again: `health: "ok"`, `infraWaitTotalS` — the outage episode is over and `infraWait` is back to `null` |
| `infra_retry_now` | an operator woke a backoff wait via `POST /retry`: phase, attempt, error, `source: "operator"`; for a rate-limit wait: phase, `rateLimitWait` (`type`, `resetsAt`, `since`), `source` |
| `rate_limit_wait_started` | a rate-limit wait started: phase, `rateLimitType`, `resetsAt`, `since`, `waitS` (the planned wait), `resetsKnown`, `reason` (`"rate_limit"` for a rate-limited iteration, `"preempt"` for a wait taken before starting a `claude-code` iteration whose window is nearly spent, which also carries `utilization`); the notifier is told |
| `rate_limit_wait_ended` | the rate-limit wait ended: phase, `rateLimitType`, `waitedS`, `wokenBy` (`"reset"` \| `"retry"` \| `"abort"`), `reason`; the notifier is told |
| `rate_limit_ceiling_reached` | a rate-limit wait would have taken the run past `rate_limit_max_wait_s`, so it did not start and the run ends `failed` with the rate-limit-ceiling `ending` (resumable with `ralphctl resume <run> --rate-limit-wait +N`): phase, `rateLimitType`, `resetsAt`, `waitedS` (waited by this engine process), `maxWaitS`, `plannedS`, `reason` (`"rate_limit"` \| `"preempt"`); the notifier is told, naming the reset in local time. Never an `operator_escalation` |
| the provider-refusal event (named like the refusal `ending`; SPEC.md §5.2's identifier table) | an iteration was classified `"refused"` and the run ends `failed` with the refusal `ending`: phase, `iteration`, `family`, `description`, `match` (the matched text), `httpStatus`, `errorType`, `harness`, `message` (the provider's error, scrubbed); the notifier is told, quoting that message. Never an `operator_escalation` |
| `reflect_infra_delay` | the job ended on an infra-shaped failure, so the post-terminal `reflect` iteration waits before its first attempt instead of firing into the same dead endpoint: `delayS`, `error`, `budgetS` (reflect's own, capped, outage budget). Followed by an ordinary `infra_wait` with `attempt: 0` |
| `reflect_done` | the post-terminal `reflect` iteration finished: `ok`, plus `error`/`errorClass` when it failed (same verdict as status.json's `reflect`) |
| `reflect_skipped` | the post-terminal `reflect` phase produced no verdict because a signal was already taking the engine down, or a spend cap on `reflect`/`total` refused it before dispatch or a live spend interrupt stopped it mid-attempt (`signal` is null, and the cap's action then decides the run): `attempted` (false = never started, true = cut short mid-attempt), `signal`, `reason`. No `FAILED.md` is written on this path — see status.json's `reflect` |
| `reflect_tombstone_cleared` | a successful `reflect` attempt removed a stale `reflection/FAILED.md` written by an earlier one: `path`. The alias `reflect-failed` disappears from `artifacts ls` with the file |
| `task.deferred_until_tasks` | a worker's `verdict: "deferred"` carrying `untilTasks` (#335) was applied in one `tasks.json` write: `task`, `ids` (the tasks it now waits behind, also added to its `dependsOn`), `round` (its own count of such deferrals, `deferralRounds` on the record), `proposed` (ids of the report's `proposed_tasks` that were inserted in the same write), `reason`. No progress budget, tier, verify or strike is spent, and the no-progress count is left where it stood. A task whose progress budget is spent owes a forced split, which refuses the deferral first |
| `deferred_wait.operator_needed` | nothing is selectable and the run waits for a deferred task that needs an operator: `taskId`, `reason` (`"declared"` when the worker's report said `needsOperator: true`, `"operator_files"` when `until.cmd` names the steering, rulings or amendments directory, `"long_wait"` when neither holds and the run has been idle for 6 hours) and `since`. The first two come once per task and condition; a new steer, ruling or amendment, an undefer and another task's iteration clear that memory. `long_wait` means idle for 6 hours, not that an operator is needed, and comes once per idle time, which only an iteration ends. Both memories are kept in `status.json`'s `operatorNeeded` |
| `task.deferral_released` | a deferral ended: `taskId`, `releasedBy` (`"tasks"` when the tasks an `untilTasks` deferral waits behind are all `completed`/`validated`/`superseded` or settled petitions, with `ids`; `"condition"` when an `until.cmd` poll exited 0; `"timeout"` when `max` or `deferredUntil` passed first (an `untilTasks` deferral with a time bound and no command also carries `deadlineAt` and `ids`); `"operator"` for `/tasks/{id}/undefer`). A time-only deferral (a plain `deferredUntil`) is released as on 0.40, with a log line and no `task.deferral_released`. The record's deferral fields are cleared; `deferralRounds` stays. A release that is not `"tasks"` also drops the `dependsOn` edges an `untilTasks` deferral added. When a deferral has several ways out, the first one actually met wins, each counted from the moment it became true (the tasks from the moment the write that made them done commits on the authoritative record, recorded on the task as `deferredBehindSatisfiedAt` in that same replacement of the record -- the clock is read at the commit boundary, the last step before the replacement, and read again after the temp file is rewritten to carry the stamp, which is restamped while a bound or an accepted operator request of the deferral fell after it and at or before that reading, so a bound reached while that temp file was being written comes before the tasks; the view refresh comes after the replacement, and a bound reached only during it comes after them -- so the statuses and their moment land together or not at all, whatever a repair-and-retry or the view copy refresh does after it. A write ending in a `record_write` fault before any replacement landed committed neither; one whose replacement landed and only the repair-and-retry after it failed keeps both, the statuses and their moment. A resumed engine reads the moment; it never predates the landing by a stretch in which a trigger of the deferral fell), however late the loop observes it; only the winner is committed and emits events |
| `task.deferral_poll` | one `until.cmd` poll ran (#329): `taskId`, `pollCount`, `at` (its slot), `exitCode` (`null` when killed past its bound), `timedOut`, `outputTail` (at most the last 2048 UTF-8 bytes, known secrets redacted first; a character the cut splits is dropped) |
| `task.deferral_condition_met` | the poll exited 0: `taskId`, `exitCode`, `outputTail`, `pollCount` |
| `task.deferral_timed_out` | `max` or `deferredUntil` passed with the condition still false, or a poll returned at or past that deadline whatever its exit code: `taskId`, `lastExitCode`, `outputTail`, `pollCount`, `deadlineAt` |
| `task.deferral_refused` | a further `untilTasks` deferral of a task already at `defer_behind_tasks_cap` (job config, default 3): `taskId`, `rounds`, `cap`. The refusal goes through the contract ladder and is quoted in the worker's next prompt (`status.json` `lastRefusedWorkerSplit`) |
| `task.undeferred` | an operator's `POST /tasks/{task_id}/undefer` was applied on the loop: `taskId`, `until` and `reason` (the cleared deferral), `by: "operator"` |
| `input.parked` | the run entered `awaiting_input` on a question (v0.36 requirement C.1/H.2). On a findings question: the `inputQuestion` fields `questionId`, `kind`, `trigger`, `judge`, `findings`, `cureRoundsUsed`, `cureRoundsAllowed`, `approach`, `maxApproaches`, `expiresAt`, `onTimeout` (and `planPhase` on a park a plan phase's gate raised, PRD v0.37 D.3; `unruledPetitions` on a final review park that left a petition unruled, PRD v0.42 B.1), emitted once per park (by the resumed run when the engine died before it) after `status.json` already reads `state: "awaiting_input"` and after the `operator_escalation` event carrying the full text; with `operator_input_needed_pause: false` the run never leaves `running`: the event carries `timeoutAtPark: true` and an `expiresAt` equal to the park time. On a `petition_hold` park (v0.38 A.5) and a `verified_unchanged` park (B.2/B.3) the payload is the whole `inputQuestion` except `parkedAt` (the event's own `ts`): the findings fields with `findings: []`, `judge` `null` (`petition_hold`) or `"review"`/`"verdict_gate"` (`verified_unchanged`), `expiresAt: null`, `onTimeout: "never"`, plus `heldTasks` and `text` (and `reviewStateKey` on `verified_unchanged`); never `planPhase` or `timeoutAtPark`. These two parks emit NO `operator_escalation` event: the order is the `status.json` write, `run.paused` (`reason` is the park kind), `input.parked`, a `log` event, then the park's one notification attempt (a `notification.sent`/`notification.failed` event when a notifier URL is configured) |
| `input.reminder` | one reminder of a parked run: `items`, the ids of what waits (the parked question's `questionId`). The first comes `input_timeout_min` after the park began, each further gap is twice the one before it, up to 24 hours (every 24 hours with `0`) |
| `input.timed_out` | the input timeout fired on a park, or `operator_input_needed_pause: false` made it fire at the moment of the park (v0.36 requirement E.3): `outcome` (`"cure_now"` \| `"next_approach"` \| `"exhausted_approaches"`), `judge`, `trigger`, `approach`, `maxApproaches`, `expiresAt`, `timeoutMin` (and `planPhase` on a phase gate's park). The engine then acts as if the operator had answered, accepting every finding and waiving none. A `secret` park never emits it |
| `input.answered` | `LoopSupervisor.answer` accepted an answer to an `awaiting_input` question (v0.36 requirement C; `POST /answer`, `ralphctl answer` or the hub panel). On a findings question: `outcome` (`"verified"` \| `"cure"` \| `"next_approach"`), `judge`, `approach`, `waived` / `accepted` (finding ids), `cureRounds`, `approachesGranted`, `waiverFiles`, `rulingFile` (and `planPhase` when the question was a phase gate's, `trigger: "last_cure_pass"` when the question was that park's (v0.43 A.8)), emitted once after the waivers and the note's ruling were written and `status.json`'s `inputAnswer` was persisted, just before the park is released. On a `petition_hold` park: `outcome: "petition_hold_released"`, `kind: "petition_hold"`, `approach`, `heldTaskIds`; on a `verified_unchanged` park: `outcome: "verified_unchanged_released"`, `kind: "verified_unchanged"`, `approach` -- and nothing else but the question's `questionId` and `rulingFile` (v0.42 B.5, present only when the answer carried a note, which is then recorded as a ruling): they write no waiver and no `inputAnswer`, so the event is emitted first, then `resume()` clears the park (`run.unpaused`) and the loop re-enters `worker` / `review` / `verdict_gate`. A `secret` park's own payload is `outcome: "secret_handled"`, `kind: "secret"`, `approach`, `baseSha` (and `rulingFile` the same way). Each of these payloads, and a findings answer's, also carries `questionId`, the question it answers, and `principal` when the `POST /answer` named one |
| `task.reopened` | an operator `amend --reopen` ruling took effect (v0.42 B.3): `taskId`, `previous` (`failed` or `petitioned`), `status: "pending"`, `source: "operator"`, `file` (the ruling), `approach`, `oldCriteria`, `newCriteria`. Emitted once per ruling. A reopen of a task in another status emits `amendment.refused` (`mode: "reopen"`) instead |
| `plan.external_edit_refused` | the `tasks.json` view was edited out of band and a plan write restored it (v0.42 B.3.2): `message` (names `steer` and `amend --reopen`), `taskIds`, `viewReadable`. Nothing is emitted for an ordinary refresh |
| `task.dependents_repointed` | a single steer `task-insert`, or a resolver `plan_edit` that inserts exactly one task, that `supersedes` exactly one `failed` or `petitioned` task took over that task's dependents (v0.43 A.6): `successor`, `superseded`, `taskIds` (the re-pointed dependents), `source` (`"steer-replacement"` or `"resolver-replacement"`). Emitted once the edit is accepted; never when nothing was re-pointed |
| `task.petition_superseded` | the engine skipped a `petitioned` task a `validated` task supersedes (v0.42 B.1): `taskId`, `successor`, `redirected` (the tasks whose `dependsOn` was re-pointed to `successor`), `source` (`"engine-supersession"`). The skipped task carries `supersededBy`. Never emitted without a validated successor |
| `dead_end.detected` | v0.41 A: the engine detected a dead end: `kind` (`unreachable`, `no_selectable`, `stagnation` or `validation_exhausted`), `taskIds`, `approach`, and `blockedTaskIds` / `deadTaskIds` on `unreachable` or `faultKind` on `no_selectable`. `status.json` `deadEnd` is set in the same step |
| `dead_end.resolved` | v0.41 B.7: the resolver's action was carried out: `kind`, `action` (`plan_edit` or `petition`), `taskIds`, `approach`; for `plan_edit` also `inserted`, `updated`, `skipped` (task ids), the resolver's optional `reason` and, only when an operator ruling (a recorded `amend` replacement, v0.42 B.6) backed a successor, `amendments` (one `{taskId, file, mode, ts, successor, successors}` per covered task: the ruling's identity, the first successor that carries its text and every one); for `petition` also `petition` (the obligation, which identifies it) and `petitionType`. A `plan_edit` is applied through the steer hat's own tool broker (`source: resolver`, a skip served as `task-update` with `status: skipped`) against a staged plan, written in one `tasks.json` write, and logged as a steer with origin resolver: one `steer.tool_call` per operation (`source` and `origin` are `resolver`, `op` is the resolver's operation: `task-insert`, `task-update` or `skip`) and the status applier's own `amendment_status_applied` per skip (`previous` is the status the task held, `source` `steer`, `origin` `resolver`) |
| `dead_end.escalated` | v0.41 B.7: a dead end went to the operator instead of being resolved: `kind`, `taskIds`, `approach`, `reason` -- `resolver` (the resolver escalated; also `question`, and the run parks in `awaiting_input`), `budget` (`dead_end_resolutions` or `dead_end_resolutions_per_task` was spent, so the resolver was not dispatched) or `contract` (the resolver's contract ladder was exhausted). The configured notifier receives it |
| `run.paused` | optional; the run is held: `reason` is `operator` for a `POST /pause` that takes effect, or the engine's `pauseReason` for an `awaiting_input` park persisted to `status.json` |
| `run.unpaused` | optional; the run's pause ended: `pausedS`, the seconds it was held (from the first `run.paused` of the stretch) |
| `git.timeout` | a git read the engine takes (the task-boundary commit scan, the head, diff and fingerprint readers of the progress witness, the clean-tree check) outlived its bound (`timeoutS`: 30 s for the commit scan and the changed-paths diff, 10 s for `rev-parse HEAD`, `ls-files` and `status --porcelain`) and failed open exactly as an unavailable `git` does: `level: "warning"`, `subcommand` (the git subcommand), `command` (`["git", <subcommand>, <its arguments>]` -- the engine's own `-C <workspace>` and `-c safe.directory=` prefixes are not included -- with every URL's userinfo replaced by `***` and every known secret value masked, so a credential-bearing `workspace_push_remote` is never recorded), `timeoutS`, and `ref` (the sha or `base..head` range when the read was about one, else `null`). One event per timed-out read; the run carries on |
| `deadline_extended` | the job deadline moved out after an infra wait, an operator pause OR a rate-limit wait: `waitedS`, new `deadlineAt`, `reason` (`"infra wait"` — also phase/attempt/`infraWaitTotalS` — or `"operator pause"` — also `pausedTotalS` — or `"rate limit wait"` — also phase/`rateLimitWaitTotalS`) |
| `spend.warning` | a cap's spend first reached 80 % of it (once per overall cap, once per approach for a per-approach cap; marks persist in `status.json` `spendWarned`): `hat` (the capped key, a hat, a provider or `total`), `level` (`overall`/`per_approach`), `approach`, `cap`, `spend`, `threshold` (`0.8`), `source`, and `kind: provider` when the key is a provider (a hat's or `total`'s event carries no `kind`). The engine POSTs it to the configured `notifier_url` itself, as the `notify` tool does (`{"text": ...}`), so a `notification.sent`/`notification.failed` event follows; with no `notifier_url` nothing is sent. Only a run with caps emits it |
| `budget.warning` | a run budget is near, written at an iteration boundary before the next `iteration.start`: `budget: "iterations"` with `used` and `limit` (`used`, the iterations counted against the budget with every refund subtracted, is at least 80 % of `limit`), or `budget: "deadline"` with `deadlineAt` and `remainingS` (at most 20 % of the time from this launch's start to the current deadline, extensions included, is left). Once per crossing: `status.json` `budgetWarned` names the budgets warned about, and one that is no longer near at a later boundary can warn again |
| `plan_review.rejected` | the peer plan reviewer objected, or named no usable verdict, and the engine acted on it: `approach`, `revisionsUsed`, `settled`. `settled: false` means the planner gets another revision (counted in `revisionsUsed`); `settled: true` means the plan goes ahead regardless (bound reached, or revision refused over recorded work) and `revisionsUsed` is the number already used. None for an approval or for the re-ask of an interrupted reviewer |
| `spend.exhausted` | a hat was about to be dispatched past a spent spend cap (`spend_caps`, #321) and was not (any dispatch: an iteration, one of its internal retries, a router call or a contract re-ask; `refusedHat` names the hat, `router` for the router): `hat` (the capped key, a hat, a provider or `total`), `kind: provider` when the key is a provider, `level` (`overall`/`per_approach`), `cap`, `spend`, `action` (`replan` for a per-approach cap on a non-last approach, from whichever step was about to dispatch; `exhausted` otherwise, for the post-terminal `reflect` too: it is held to the same rules, so a refused or interrupted reflection replaces the outcome the job had settled), `refusedHat`, `source`. Only a run with caps emits it, and the engine POSTs it to the configured `notifier_url` like `spend.warning` |
| `spend.unpriced` | an iteration on a capped hat, or on a model whose provider carries a cap, came back unpriced and was counted at the highest rate the pricing chain knows for the model's family: `hat`, `model`, `rate` (USD per million tokens), `counted`, `number`, and, when the provider carries a cap, `kind: provider` and `provider`; `counted` is the amount added to that provider's overall and per-approach counters |
| `spend.interrupted` | a live iteration's running cost plus the capped key's own prior spend (the hat's counter for a hat cap, the provider's counter for a provider cap, the run total for `total`) reached a spend cap and the runner ended it through the `iteration_timeout_s` kill path (completion claim discarded, workspace edits kept): `hat` (the capped key, a hat, a provider or `total`), `kind: provider` when the key is a provider, `level` (`overall`/`per_approach`), `cap`, `spend`, `overshoot` (`spend - cap`), `source`, `iterationHat`. Only a run with caps emits it |
| `budget_changed` | the iteration budget was changed in flight via `PATCH /config/budget`: `field: "iterations"` (also `"maxApproaches"`/`"iterationTimeoutS"`/`"jobDeadlineEpochS"`/`"curePassCeiling"`/`"inputTimeoutMin"`/`"rateLimitMaxWaitS"`/`"spendCaps"` — task 003/#94 (a) and task 010/v0.27 requirement C.3 widen the knob, never the event's own shape), `previous`, the new value under the field's own key (`iterations`/`maxApproaches`/`iterationTimeoutS`/`jobDeadlineEpochS`/`curePassCeiling`/`rateLimitMaxWaitS`), `delta`, `iterationsUsed` (`iterations` field only), `source: "api"`, and `principal` when the `PATCH` named one |
| `notification.sent` / `notification.failed` | the engine-owned `notify` hat tool (or the engine's own operator-escalation notifier) POSTed to the configured notifier URL: `endpoint`, `textSha256`, `httpStatus`. A successful send (2xx) emits `notification.sent`; an unconfigured URL, a connection error, or a non-2xx status all emit the distinct `notification.failed` instead -- never `notification.sent` for a send that did not actually succeed (requirement B.1, #197). v0.23 requirement A.7 (#224, task 017): a failing POST is retried exactly ONCE, immediately, with no backoff, before either event is recorded -- `httpStatus` on the event is always the LAST attempt's own status, and exactly one of the two events is ever recorded per call (two failures in a row still record one `notification.failed`, not two). Task cure-01-01-3 (v0.26 requirement A.4's own DoD 1): this per-call retry-once is the default of every engine-side call that names no attempt count (a hat's `notify` tool, the engine's own non-park notices); an operator-escalation delivery attempt (below) disables it (`max_attempts=1`) so its own outer retries are the ONLY retrying that happens, and each escalation attempt still emits exactly one of these two events, one real POST per event. The single best-effort park notification (`_notify_input_event`: the plan-phase gate's park, the `petition_hold` and `verified_unchanged` parks, every park's reminder and timeout message) also passes `max_attempts=1` and has NO outer retry: one POST, one event, and a failure is final |
| `notification.escalation` | v0.44 C: one per escalation message, written after the park or `operator_escalation` it reports and before any send, whether a notifier is configured, unreachable or absent; retries write no other one. The event's own `id` identifies the escalation. Fields: `runId`; `stage` (`raised`, `reminder` or `timed_out`); `reason` (for `raised`, the park key of review's or the peer gate's findings park, as SPEC.md §5.2's identifier table spells them, or `commit_secret`, `phase_gate_operator_input_needed`, `verified_unchanged`, `petition_held`, `petition_hold`, `dead_end`, `dead_end_budget` or `dead_end_contract`, or the reason of a `deferred_wait.operator_needed` event, `declared`, `operator_files` or `long_wait`; for `reminder` and `timed_out`, the question's trigger); `approach`; `planPhase` (or `null`); `question` (`{kind, trigger, expiresAt}` of the question the message is about, or `null`); `taskIds` (the held tasks of `petition_held` and `petition_hold`, the tasks involved in a dead end, the deferred task of an operator wait, else `[]`); `hubPath` (`/#/run/<run-id>`, no origin); `text` (the message without its `hub:` line, scrubbed, cut at `MAX_NOTIFY_CHARS`). A resolver's escalation gives only its park's event; a timeout's `question` is the one that timed out, and with `operator_input_needed_pause: false` a timeout writes none. Not a send: the run record's notifications section does not count it. Older runs have none: fall back to `operator_escalation` and `inputQuestion` in `status.json` |
| `notification.escalation_undelivered` | v0.26 requirement A.4 (task 004, #269), tightened by task cure-01-01-3 (the same requirement's DoD 1, "at most 3 escalation delivery attempts"): an operator-escalation notification (`_park_for_input`/`_park_for_commit_secret`) never reached the notifier after up to 3 delivery attempts with bounded backoff between them (60s, then 120s -- 180s total) -- and those 3 attempts are also the TOTAL count of real notifier HTTP POSTs made, never 3 attempts each silently paying for a second internal retry: `reason` (the escalating pause's own `operator_escalation.reason` string -- also its persisted `pauseReason`). Each of the up-to-3 attempts still records its own honest `notification.sent`/`notification.failed` event above, unchanged; this is the ADDITIONAL, distinct event marking that the escalation itself was never delivered at all -- never emitted when any attempt succeeds. The `petition_hold` and `verified_unchanged` parks are not escalations and never emit it: each makes one best-effort notification attempt, with no retry |
| `task.criteria_repaired` | one of the two lexical plan-ingestion lints had already computed a lossless, lint-clean rewrite of a criteria and the engine applied it instead of refusing the whole proposal and re-asking the hat (#209): `taskId`, `oldCriteria`, `newCriteria`, `lints` (the lint names applied), `source` (`"plan-ingestion"`, which also carries `hat`/`attempt`, or `"cure-insertion"` when the text was a curable finding's `cured_when` becoming a cure task's criteria) |
| `petition.remedy_task_inserted` | a REFUTED petition adjudication whose remedy is WORK rather than advice (`remedy_type` `substance`) became one cure task (a chain of them for a marked list longer than five items, PRD v0.43 A.6: one event per part, each `finding` carrying `chain_part`/`chain_parts`), on the same path a curable rejection's cure task takes (#209): `approach`, `obligation`, `taskId`, `finding` (the synthesized blocking-finding record). Emitted from both the mid-run adjudication episode AND an ordinary run-ending review pass alike (v0.23 requirement D.2, task 019, #220), and it spends no cure-pass budget |
| `petition.form_reverify_recorded` | PRD v0.43 A.7: review REFUTED a `petitioned` task's petition with a `form` remedy; the task keeps its status and carries a pending form re-verification (`tasks[].formReverify`): `taskId` |
| `petition.form_reverify_cancelled` | the pending form re-verification was dropped before its verdict applied (a settlement, a validated task superseding it, or an operator status ruling): `taskId`, `reason` (`settled`, `superseded`, `status_<status>`, `task_gone`) |
| `petition.form_reverify_decided` | the one engine-run verify of the task's own criteria decided it: `taskId`, `outcome` (`validated`, with the remedy recorded as one debt row, or `failed`) |
| `task.dependency_repointed` | an existing task's whole `dependsOn` list was replaced (#209, task 003, task 004): `taskId`, `removed`, `added`, `dependsOn` (the new full list), `reason`, `source` (one of `"worker-repoint"` -- a worker's optional `proposed_task_updates` report re-pointed a task the harness itself derives as blocked off a `failed`/`skipped` ancestor -- or `"steer-replacement"`/`"resolver-replacement"` -- a single replacement insert took over the dependents of the `failed`/`petitioned` task it supersedes (v0.43 A.6) -- or `"cure-insertion"` -- either the engine's own `state._repoint_dependents_onto_cure_task` re-pointing a dependent of a `failed` task onto the cure task inserted for it, or `petitions.apply_confirmed_petition_adjudications` adding a CONFIRMED entry's `replacement_task_id` to each dependent of the `petitioned` task it settles, which keeps its status and its edge, so `removed` is empty). The accepted-write sibling of `task.dependency_edge_rejected`; for `"worker-repoint"` the same `reason` is also appended to that task's own `notes`, so the re-point is legible from the task record as well as from the event stream |
| `task.pre_cure_head_recorded` | `state.insert_cure_tasks`'s `invalidates` walk just re-opened a plan's own lane-evidence RECORD task (v0.23 requirement B.2, task 006, #221): `taskId` (the record task's own id), `sha` (the workspace HEAD the cure pass that re-opened it started at -- `"<sha>"|null`, the SAME value just written into `status.json`'s `preCureHeads` map under the same `taskId` key), `priorStatus` (cure-01-05, PRD requirement B.3/B.4, F05, #221 -- the record's own ACTUAL status immediately before this reopen, the SAME value just written into `status.json`'s `preCureStatuses` map under the same `taskId` key), `approach`, `cureTaskId` (the cure task this re-open's edge now chains to). Never emitted for a verification or freshly-appended retake task -- only the record itself. Read back by `state.records_pending_reconciliation` (v0.23 requirement B.4, task 008, #221), keyed on this event's own `cureTaskId`, once that same cure task reaches `completed`/`validated` — and, when several cure tasks of one pass re-opened the same record against the same `sha`, only once every one of those owners has |
| `cure.criteria_carried` | v0.43 requirement A.4: a resolver or steer insert that supersedes a review cure had the cure's effective `cured_when` (the superseded cure's own, never a reopened earlier pass's root; the operator ruling's version when one replaced it; nothing for a waived cure) appended to its `successCriteria`: `taskId`, `supersedes`, `rootId`, `clause`, optional `ruling` (the ruling file), `source` (`resolver` or `steer`). Emitted once the edit is accepted; none when the clause was already present |
| `cure.sweep_reopened` | PRD v0.29 requirement B.2/B.3 (#280, task 003): `state.insert_cure_tasks` just re-opened a `tasks[].sweep: true` task -- `validated`/`completed` back to `pending` -- because this call inserted at least one cure task: `taskId` (the sweep task's own id), `oldStatus` (the status it held immediately before this reopen), `cureTaskIds` (every cure task id this pass inserted, in finding order -- not only the one belonging to whichever finding's `invalidates` happened to name the sweep's own path, since the sweep's `dependsOn` edge is added for every cure task this pass inserted). Its pre-cure head is persisted into `status.json`'s `preCureHeads`/`preCureStatuses` maps and emitted on `task.pre_cure_head_recorded` (one entry per cure task id in `cureTaskIds`), the exact same path the `invalidates` walk already uses. A sweep this SAME call's `invalidates` walk already re-opened is re-opened once, not twice, and emits exactly one of these events too (`oldStatus` is the status it held before the call began; its pre-cure head is the walk's own `task.pre_cure_head_recorded`, not a second write). Never emitted for a sweep that was not `validated`/`completed` to begin with (it still gains the `dependsOn` edge on every cure task this pass inserted, silently) |
| `contract.recovered` | PRD v0.29 requirement C.1 (#281, task 005): `_step_worker`'s last non-blank line was not a JSON **object carrying a `verdict` key** at all (never merely schema-invalid -- a present-but-invalid `verdict`, e.g. `{"verdict": "done"}` or `{"verdict": null}` (key presence decides, never the value), skips this path entirely and takes the pre-existing generic schema ladder instead, which fires `contract.violation`/`contract.agent_fault`, not this event, even if ITS own recovery happens to land on the same fenced block), and `_extract_validated_fenced_payload` found and validated a fenced ```json block elsewhere in the reply (the iteration-22 shape): `hat` (always `"worker"` from this call site), `source` (always `"fenced"`), `taskId` (the task assigned this iteration, if any). The recovered payload is used exactly as if it had been the last line, with no model call at all -- the same zero-call scan `_ask_contract_fix` already runs before any re-ask |
| `worker.verdict_absent` | PRD v0.29 requirement C.3 (#281, task 005): the worker reply's last non-blank line was not a JSON **object** at all -- plain prose, a bare JSON scalar/list, or the retired `<promise>COMPLETE</promise>` whole-plan marker, which drives no decision here either: `taskId` (the task assigned this iteration, if any). Never fired when the last line IS a JSON object, with or without a usable `verdict` -- a verdict-less object enters the ladder instead (C.2), and this event never fires for it even on that ladder's own exhaustion (`contract.agent_fault` is that path's own record). No model call, no ladder, and the reply text itself is never carried on this event |
| `task.verify_skipped_exhausted` | a task reached the verify dispatch in `awaiting-validation` with `validationAttempts >= VALIDATION_ATTEMPT_LIMIT`: `taskId`, `validationAttempts`, `limit`. No verifier runs; the task moves to `failed` with `failureKind: validation-exhausted`, and the run parks on it as after a third rejection |
| `task.repoll_backoff` | PRD v0.29 requirement A.1-A.4 (#279, task 001): a **re-poll** -- a worker iteration on its assigned task that ends `no_verdict` with a `progress_claim` reading `corroborated: false` and `deltaSize: 0` -- is the SECOND or later one in a row on that task: `taskId`, `consecutiveCount` (the ladder position, `2`/`3`/`4`/...), `backoffSeconds` (`min(600 * 2 ** (consecutiveCount - 2), 1800)` -- 600/1200/1800, capped), `deferredUntil`. The engine defers the task back to `pending` (`deferredUntil`/`deferredReason` naming the backoff and the count) instead of letting the ordinary four-witness no-progress formula see this pass, so witness (d) (`tool_activity`) never resets on a re-poll's own tool calls and the SECOND-through-later re-polls never touch the no-progress counter either -- only the FIRST re-poll of a run of them is counted by the ordinary formula. A corroborated claim on the task resets the consecutive count, so the next re-poll after it does not back off |
| `task.un_reopened` | `state.apply_task_status_change` took the declared un-reopen edge (v0.23 requirement B.3, task 007, #221): `taskId`, `previous` (always `"pending"`), `status` (the restored terminal status -- since cure-01-05 (PRD requirement B.3/B.4, F05, #221) and task 001 (F04), whichever of `"completed"`/`"validated"`/`"failed"`/`"skipped"`/`"superseded"`/`"petitioned"` the record genuinely held before the reopen, read from `preCureStatuses` rather than guessed from `cfg.vigilant`; all six are declared out of `pending` in BOTH variants, so this event is emitted for the same restore whichever verification mode is in force), `source` (`"cure-reconciliation"`, or `"operator"` since v0.38 (#306, #320) for an operator `--status` ruling on a task in `preCureStatuses`; `"cure-reconciliation"` names `LoopSupervisor._reconcile_pre_cure_heads`, the completion-path hook that diffs a re-opened record's persisted `preCureHeads` sha against HEAD on the cure task's own completion — the LAST completion, when one pass's several cure tasks re-opened the same record — and takes this edge only when that diff never touched the record's cited path: this is the engine's OWN reconciliation of a status it itself persisted, never an operator ruling's or the steer hat's `task-update` claim -- both reach the same `apply_task_status_change`, but `transitions.task_status_report_errors` refused the un-reopen edge for both callers until v0.38 (`allow_un_reopen_restore=True` only for `source == "cure-reconciliation"`, cure-01-05-2, generalized to every non-engine caller at `88fe9d69`); since v0.38 an operator ruling on a cure-reopened task is accepted (`cure_reopened=True`) and the steer hat and every other hat are still refused, so this field reads only `"cure-reconciliation"` or `"operator"`), `reason` (for `"operator"`, the ruling's own text), `file` (for `"operator"` only, v0.38 C.2: the ruling file, so a reader can tell which ruling took effect). Emitted INSTEAD of `amendment_status_applied` for exactly this one transition (`transitions.is_un_reopen_transition`) -- every other transition through the same function still emits that generic audit event unchanged. Cure-01-01 (PRD requirement B.2/B.5, DoD 2, #280): never emitted for a `tasks[].sweep: true` task -- `state.records_pending_reconciliation` excludes every sweep outright, before computing any diff, so a re-opened sweep stays `pending` whatever paths the cure's own diff touches and this event never names it |
| `amendment.refused` | the engine refused an operator status ruling when it applied it (v0.38 C.2, #306): `file` (the ruling file under the amendments mount), `taskId`, `previous` (the task's current status), `status` (the ruled status), `reason` (the engine's own refusal reason, the same text `ralphctl amend --status` gives at record time). Emitted once per distinct `(file, previous, status, reason)`, and not at all once a ruling for the same task recorded after it (a later ruling file) has taken effect; `ralphctl amend <run> --list` shows the ruling as `refused: <reason>` and `ralphctl status` names it until such a later ruling is applied (`amendment_status_applied` or `task.un_reopened` with `source: "operator"`) |
| `review.verdict_synonym_normalised` | the review payload said `fail`/`failed` where the contract's own negative verdict is `rejected`, so the engine rewrote the one field and acted on what the hat plainly meant instead of burning its whole re-ask ladder over the wording (#209): `approach`, `claimed_verdict` (the word the hat literally wrote), `normalised_verdict`. One-directional — no synonym maps to `verified`, so a wrong guess can only land on the negative word; from there the payload is treated exactly like a literal `rejected`, which still includes `review.verdict_recomputed`'s correction of a refusal whose own findings are all residual |
| `router.decision` | one completed router call on either routed state (task 002, #278 B.7): `state` (`"task_selection"` or `"plan_review"`/the ambiguous state's own name), `candidateIds` (the task ids or the state's own edge targets considered), `deterministicPick`, `choice` (what was actually taken), `reason` (the router's own one-line reason on the task-selection axis; empty string on the edge-based axis, which never asks for one), `fallback` (bool), `fallbackCause` (`"unparseable"` \| `"non_candidate_id"` \| `"timeout"` \| `"illegal_target"` \| `null` -- set iff `fallback` is true), the resolved `model`, and the call's own `tokens`/`costUSD`; a `task_selection` event also carries the optional `iteration`, the number of the worker iteration whose task it selected (absent from a `plan_review` event and from an event written before the field existed). Emitted from `LoopSupervisor._emit_router_decision_event`, called once per completed decision from both `_route_with_router` (the `plan_review` entry over its real peer-gate edges, deterministic pick `worker` via `plan_review_revision_bound_reached`; `_step_plan_review` itself never calls the router, so the live peer gate emits none) and `_route_task_selection` (task-selection, asked only when `scheduler.pending_candidates` finds 2+ runnable tasks and `route_task_selection` is on) |
| `review.finding_downgraded` | v0.27 requirement B.3 (#274, task 006); cure-01-01 (VG-01): on a CONFIRMATION review (at least one `cure-lineage.json` entry naming the approach under review has `kind` `"granted"` -- `LoopSupervisor._is_confirmation_review` -- and the rule reads the MOST RECENT of those, `_latest_granted_cure_pass`; a REFUTED-petition remedy insertion's own `kind: "remedy"` entry never triggers this on its own, and never replaces or narrows which granted pass's findings this rule reads), a blocking finding carrying no `reopens` value that RESOLVES to one of the current confirmation section's own listed cure task ids (cure-01-02-2, PRD B.3/B.5: `LoopSupervisor._confirmation_review_listed_cure_task_ids`, itself keyed on that same most recent GRANTED pass; an unrelated or unresolved `reopens` string is treated exactly like no `reopens` at all, never a bypass of the confirmation scope) and no `regression: true` (the failure is caused by a change inside the diff range) is downgraded to `severity: "residual"` before the verdict is computed (`findings.apply_confirmation_review_downgrade`, applied inside `LoopSupervisor._review_findings_channel`, so the review contract ladder and `_review_verdict` both judge the post-downgrade list and a `verified` claim beside such a finding is accepted without a re-ask): `approach`, `clause`, `evidence` (the downgraded finding's own text); once per downgraded finding per review pass. Never emitted on a first review of an approach (`LoopSupervisor._is_confirmation_review` is `False`) or from a mid-run adjudication episode or mid-plan review, and never for a finding that carries a resolving `reopens` or `regression: true`, or that claims one of the two things that always stay blocking regardless via the finding's own optional `always_blocking_exception` field (`findings.confirmation_review_exempt`, never a text match over `clause`/`evidence`) -- `"exposed_secret"` or `"absent_behavior"`, its only two accepted values |
| `review.accepted_findings_unavailable` | PRD v0.43 A.2.1: the engine recorded the accepted review's findings as unavailable (`artifacts/review-accepted/held.json` says `unavailable` or could not be written: the files could not be read (when the accepted dispatch's last runner start began, or when it returned), another writer of the findings files was alive while that start or the answering contract re-ask ran, the record could not be written, or a repaired contract re-ask ran over findings files that could not be put back first), so no finding-derived cure is derived from them: `approach`, `reason` |
| `diff_range.unknown` | PRD v0.42 A.3 (warning level): a confirmation review or phase review was built over a workspace in which no git checkout resolved a head, so its `### Diff range` says the range is unknown rather than printing `None..None`: `workspace` (the workspace path) and `message` |
| `review.checkpoint_set_aside` | PRD v0.42 B.1 (with a warning log line): review's early `verified` checkpoint (`record-verdict`) was not concluded on because petitions are outstanding and a checkpoint carries no rulings on them, so the run is not VERIFIED from it -- review is asked again while budget remains, otherwise the run takes the unjudged hold: `approach`, `verdict`, `obligations` (each outstanding petition's obligation) |
| `rejection.waiver_withheld` | PRD v0.42 B.1: a review rejection whose blocking findings are all waived was NOT taken as verified because an outstanding petition has no CONFIRMED/REFUTED ruling; the ladder climbs as for an unwaived rejection: `judge`, `approach`, `petitions` (the undisposed obligations) |
| `phase_gate.due` | PRD v0.37 requirement B.5/C.1 (#313): a plan phase before the last became due (gate `closed`, every task terminal) and its phase review is dispatched; the gate reads `reviewing` from this event until the verdict is applied: `planPhase`, `approach`, `round`, `startHead`, and `edge` (the `worker -> review` edge reason, present only when a worker exit was redirected here). Never emitted for the last phase or on a plan without phases |
| `phase_gate.rejected` | PRD v0.37 requirement D.4 (#313): a phase review or phase peer gate rejection took the cure rung -- cure tasks were inserted in that phase (`insert_cure_tasks(..., phase=)`), the `cure-lineage.json` entry carries `planPhase`, the phase's `rounds` went up by one, one round was counted against the approach (the same allowance as the final review and the final peer gate), and the gate stays `closed`: `planPhase`, `approach`, `round`, `judge` (`review` or `verdict_gate`), `blockingFindings` (the blocking-finding count), `taskIds` (the cure tasks), and `edge` (present only when a worker exit was redirected here). The phase is due again once its cure tasks are terminal, and its re-review carries a phase-scoped `## Confirmation review` section |
| `phase_gate.passed` | PRD v0.37 requirement C.4 (#313): a `verified` phase review (and, with `peer_verdict_gate` on, a peer approval) set the gate `passed`: `planPhase`, `approach`, `round`, `records` (the `artifacts/phase-reviews/<phase>-r<round>-review.json` and `.md` paths, plus `-verdict_gate.json` and `.md` when the peer gate ran), `nextPhase` (the phase that is now open). Never emitted for the last phase |

Every event also lands in `events.jsonl` in the run dir with a monotonically
increasing `id`. That file is append-only **across resumes**, so a terminal
`state` event can sit in the middle of the log — the `running` state event a
resuming engine emits supersedes it, which is what lets a follower tell a
historical marker from the run's real terminus (see `ralphctl watch` in
[cli.md](cli.md)).

### `GET /artifacts` and `GET /artifacts/{path}`
List (recursive, with sizes) and download files from the artifacts dir.

### The hub's artifact routes
The hub (`ralphctl ui`) reads a run's `artifacts/` straight off disk through
routes, whether or not the run is live. Each resolves the name through
`state.artifact_relpath` alone; a name with `..` (also `%2e%2e`), a leading `/`
or a NUL is refused with `404`. A backslash is a character of a name like any
other. No link below the run directory is followed, in any component of the
path. A link is listed as an entry of kind `link` with `size` and `mtime` `null`,
`sizeDisplay` `(link)` and no target; when `artifacts/` itself is a link, the
listing is that one entry, named `artifacts`. The file routes answer for a link,
or for a path behind one, as for a file that does not exist, and say that it is a
symbolic link: the text view with `kind: link`, `exists: false` and `bytes:
null`, the raw route with that sentence as its text, and the download route with
it in the `404`. The summary counts regular files only and names an alias only
when its file is one; its `notice` is `(no artifacts)` only when the listing is
empty too.

- `GET /api/runs/<id>/artifacts-summary` returns `{runId, count, capped,
  aliases, notice}`: the number of files under `artifacts/` (a walk that stops
  at 5000 files, `capped: true` then), and one `{key, path, title, size,
  sizeDisplay}` per well-known alias that exists. It opens no file; the run
  page's poll calls it instead of the listing.
- `GET /api/runs/<id>/artifacts?offset=&limit=&q=&dir=&top=` returns one page,
  `{runId, total, offset, limit, entries, notice}`. `limit` defaults to `200`
  and is clamped to `1000`. Each entry has `path` (relative to `artifacts/`),
  `name`, `size`, `mtime`, `key` (the well-known alias, or `null`), `title`,
  `sizeDisplay` and a `kind` taken from the file name's extension alone:
  `image`, `markdown`, `json`, `html`, `text` or `binary`. `q` is a
  case-insensitive substring match on the relative path. Without `dir` the
  entries are every file, flat, in path order. With `dir` they are that
  directory's direct children, subdirectories first as entries of kind `dir`
  carrying `fileCount`; `top=1` (no `dir`) is the same one-level view of the
  artifacts root. The listing stats files and never opens one. `notice`
  is `(no artifacts)` for a run that left nothing.
- `GET /api/runs/<id>/artifacts/<path>` is the text view of one file. It reads
  at most 1 MiB (`ARTIFACT_PREVIEW_MAX_BYTES`) in total, kind sniff included:
  `content` holds the text,
  `truncated` is `true` when the file is larger (with a worded
  `truncationNotice`), and `bytes` is always the full size. A file no preview handles returns its `kind` and size and no `content`.
  Images are served by `GET /api/runs/<id>/artifacts-raw/<path>` up to
  `ARTIFACT_INLINE_MAX_BYTES` (5 MiB).
- `GET /api/runs/<id>/artifacts-download/<path...>` streams the whole file, of
  any size or kind, as `Content-Disposition: attachment` with
  `Content-Type: application/octet-stream`.

## Steering & control

### `POST /steering`
Body: `{"message": "<markdown>", "name": "optional-slug"}`. Writes the next
`NNN-<slug>.md` into the steering inbox. Delivered to the next `planning`/`worker`
iteration and marked consumed once that iteration finishes cleanly — an iteration
that dies leaves it pending for the next one (`GET /steering`).
`202 {"file": "003-optional-slug.md"}`.

### `GET /steering`
Lists this run's steering messages, oldest first — one entry per
`steering/NNN-<slug>.md` file:

| field | meaning |
| --- | --- |
| `file` | the file name — the engine's own identifier for an entry (`POST /steering` returns it, the `steering.received`/`steering.consumed` events name it) |
| `seq` | the engine-assigned sequence number, as an int |
| `name` | the operator-supplied slug (the file stem without its sequence prefix) |
| `ts` | when the message arrived (the file's mtime — it is written once, atomically) |
| `state` | `pending` \| `outstanding` \| `applied` (task 007, #122): `applied` is consumed for good (`settled: true`, or task 006's redelivery cap giving up on it); `outstanding` is a message that HAS been delivered and judged `settled: false` (task 006's `steerRedeliveries` above) and is not currently consumed on disk, waiting for the next actionable iteration; `pending` is a message no iteration has ever looked at yet |
| `consumed` | the same fact as a bool (the pre-v0.6 key, unchanged) |
| `bytes` / `hasBody` | size, and whether there is any non-blank text |
| `body` | the message text |
| `principal` | who sent it: the [`X-Ralphd-Principal`](#request-headers) of the `POST /steering` or `POST /interrupt` that stored the message. A name, not a credential. Absent when the request named nobody. It is kept when the message is settled or redelivered, and it is not written into the message file or into a hat's prompt |

A run nobody steered answers `[]`. The entries come from the single shared
reader `ralphd.engine.state.steering_entries`, which the hub also uses to read
`<run>/steering/` directly when a run's container is gone (`GET
/api/runs/<id>/steering`, docs/cli.md), so a live answer and a
container-gone answer describe the same run identically. Which *iteration*
consumed an entry is in the `steering.consumed` event (`GET /logs`), not here.

An entry stays `pending` until an actionable iteration that carried it in its
prompt has *finished cleanly*: a failed, interrupted or timed-out iteration
leaves it `pending`, and the next `planning`/`worker` iteration is handed it
again. Delivery is at-least-once, application at-most-once — the marker append is
idempotent, so re-delivery can never make one note `applied` twice. What each
attempt was handed vs. what it consumed is in that iteration's `meta.json`
(`steeringDelivered`/`steeringConsumed`, `GET /iterations`).

### `POST /rule`
Task 013 (v0.23 requirement A.2, #224): the operator answer channel. Body:
`{"text": "<markdown>", "name": "optional-slug"}`. Writes the next
`NNN-<slug>.md` into `<run-root>/rulings/` — deliberately NOT the same
directory `amend` writes to (`<config-root>/amendments/`), since `POST
/rule` is handled in-container and needs write access there. `202
{"file": "003-optional-slug.md"}`; `422` when `text` is missing or blank;
`409` once the job is finished.

The file starts with header lines, then a blank line and the text: `signature:`
(when one was recorded), `ts:`, and `principal:` when the request named one in
[`X-Ralphd-Principal`](#request-headers). The same holds for the ruling a
`note` sent with [`POST /answer`](#post-answer) records, with that request's
header. No prompt includes the `principal:` line.

The ruling's `signature` (rendered next to it in every subsequent prompt) is
resolved from THIS RUN'S OWN `status.json` at write time —
`rejectionSignatures[str(approach)]` — never from anything in the request
body, so a ruling can never be misattributed to a signature the caller
merely claims. A distinct command from both `steer` (discounted by review
by design) and `amend` (binds review but not verify, and is orphaned by a
replan renumbering task ids): a ruling reaches BOTH review and verify, and
is keyed to the rejection signature rather than a task id, so it survives
exactly the replan an amendment does not.

A ruling never releases anything (v0.36 requirement D.1): filing one records
it and it reaches both judges and planning, whatever state the run is in. A
run parked in `awaiting_input` stays parked until `POST /answer` (or the input
timeout) leaves it, a `POST /reopen` applying a reopen of a `failed` or `petitioned` task
that a `dead_end` or `petition_hold` park names releases it
(v0.42 B.3, below), or `POST /abort` ends the run `aborted` (v0.42 B.4); an
operator `paused` hold stays as it was until `POST /resume` (`ralphctl unpause`) or `POST /abort`.

### `POST /reopen`
v0.42 B.3: the engine half of `ralphctl amend <run> <task> --reopen --file
<ruling>` (see [cli.md](cli.md)). The CLI records a `mode: reopen` ruling on the
host (the read-only amendments mount) and then rings this route, with no body, so
a parked run wakes at once. The route applies every recorded `--reopen` ruling
the engine has not yet decided on (`LoopSupervisor.apply_operator_reopen_rulings`,
which the worker and review step boundaries and the engine's start also call, so
a ruling recorded while the engine was down is applied when it comes back).
Response: `{"decided": [{"file", "taskId", "applied", "previous", "reason"}]}`,
empty when there was nothing to apply. `409` when the job has finished.

A `failed` or `petitioned` task goes to `pending` in one write:
`validationAttempts` is `0` (the spent count is kept as
`priorValidationAttempts`), `failureKind` and `tierLadderExhausted` are dropped,
and `successCriteria` is the ruling text, with `criteriaFingerprint` and
`criteriaOfRecord` moved with it. A `dead_end` or `petition_hold` park that names
the task is released as a bare `answer` releases it (`input.answered`,
`dead_end_released` / `petition_hold_released`). A task in any other status is
refused for good: nothing is written and an `amendment.refused` event
(`mode: "reopen"`, `reason` naming the status) is emitted. A ruling is decided
once, across engine restarts too, and a ruling recorded against another approach
is not applied.

### `POST /answer`
v0.36 requirement C: the one route that answers an `awaiting_input` findings
park. `ralphctl answer`, the hub's answer panel (`POST /api/runs/<id>/answer`,
a proxy to this route) and this route reach the same writer,
`LoopSupervisor.answer`. Body, every key optional:
`{"waive": ["F1"], "accept": ["F2"], "cureRounds": 1, "approaches": 1,
"note": "<markdown>", "name": "optional-slug"}`.

A `secret` question (`inputQuestion.kind: "secret"`, a secret found in a commit,
v0.36 C.5) takes `{"secretHandled": true}`, optionally with `note` and `name`
(v0.42 B.5, below): `409` (nothing written, the park stays held) when
`secretHandled` is absent or `false`, when `waive`, `accept`, `cureRounds` or
`approaches` is sent with any value other than `null` or `[]`, and while the
commit scan of the question's `baseSha`..current HEAD still hits (the message
names the commit, part and variable, never the value). Once the range scans
clean the park is released, `input.answered` is emitted with `kind: "secret"`
and the worker continues. The response is `{"outcome": "secret_handled",
"kind": "secret", "approach", "baseSha"}`, plus `rulingFile` when the body
carried a `note`: that note is recorded as a ruling under `<run-root>/rulings/`
(so `{"secretHandled": true, "note": "...", "name": "rotated"}` answers `200`
and writes the ruling), and a `note` that is not a non-empty string refuses the
answer with the park held.

A `dead_end` question (`inputQuestion.kind: "dead_end"`, v0.41 A: `pauseReason`
is the findings park's key; `inputQuestion.deadEndKind` is the dead end's kind:
`unreachable`, `validation_exhausted` and `no_selectable`, which always park, and `stagnation` when the resolver's `escalate` reply parks it;
`inputQuestion.tasks` the task ids involved, `.waitingTasks` each waiting task
with the dead tasks it waits `behind`, `.deadTasks` those with their `status`,
`.saw` what the engine saw, `.commands` the commands that answer it, each
`{command, effect}` with the run's and the tasks' ids and a `<blank>` for what
you decide, and `.text` all of it) never expires (`expiresAt: null`, `onTimeout:
never`). `POST /answer` with no option releases it (`input.answered`, `outcome:
"dead_end_released"`) after the plan was repaired; the worker loop re-reads the
plan and parks again if it is still stuck. For `validation_exhausted` it means go
on without the task: the run does not park on that task again by itself. A `no_selectable` question (a second graph
fault in one approach, whose faulty `dependsOn` edges are `.edges`, each `{from, to}`) needs no repair: the answer replans
the same approach once more. Any option is refused, as for a
`petition_hold` question, except `note`/`name`, which are recorded as a
ruling (below). A `POST /reopen` that applies a reopen of a task
`inputQuestion.tasks` names releases the park itself and needs no `answer`; a
reopen of any other task leaves the run parked. `POST /abort` ends the run
`aborted` with no answer.

A `petition_hold` question (`inputQuestion.kind: "petition_hold"`, v0.38 A.5: the
one prompt adjudication of a held petitioned task found no adjudication or left
the hold unchanged) and a `verified_unchanged` question
(`inputQuestion.kind: "verified_unchanged"`, v0.38 B.2/B.3: the final review, or
the final peer verdict gate, would be dispatched on the review state key it
already judged) share one answer contract. Their answer is the host-side
`ralphctl amend --waive|--status` ruling (or, for `verified_unchanged`, any other
change such as a commit) made beforehand; the `POST /answer` that follows only
releases the park (a `note` it carries is recorded as a ruling, below). A
`amend --reopen` of a task the `petition_hold` park holds (one
`inputQuestion.heldTasks` names) is the exception: its `POST /reopen` releases the
park itself and needs no `answer`; a reopen of any other task leaves the park held.
`POST /abort` ends a parked run `aborted` with no answer and no input timeout.

- **Values that refuse the release** (`409`, nothing written, the run stays
  parked): `waive`, `accept`, `cureRounds` or `approaches` with any value other
  than `null` or `[]` -- including `0`, so `{"cureRounds": 0}` and
  `{"approaches": 0}` are refused like `{"waive": ["F1"]}` -- and
  `secretHandled: true`. The message names what applies: the `amend` ruling
  (or the change) and then a bare `answer`.
- **Fields ignored on these parks** (the release still happens, `200`): any
  key the route does not know, `name` sent without a `note`, `secretHandled:
  false` or absent, and a `null` or `[]` value of any refusing key. So `{}` and
  a body of only `{"name": "slug"}` answer the park alike.
- **`note` and `name`** (v0.42 B.5, on every special park: `petition_hold`,
  `verified_unchanged`, `dead_end` and `secret`): a non-empty `note` is never
  dropped. Once every other check of the answer has passed (for a `secret`
  park, `secretHandled: true` and a clean commit scan), the note is recorded
  as a ruling under `<run-root>/rulings/` (`name` is its file slug, as on
  `POST /rule`) and the answer's response and `input.answered` payload carry
  its file name as `rulingFile`. A `note` that is not a non-empty string
  (`""`, whitespace, a number) cannot be recorded, so the answer is refused
  (`409`, the message names the note, nothing written, the park stays held).
  A note on an answer that is refused anyway writes no ruling.
- **The successful response** is `200` with exactly the `input.answered` payload.
  `petition_hold`: `{"outcome": "petition_hold_released", "kind":
  "petition_hold", "approach", "heldTaskIds"}` (`approach` is the question's;
  `heldTaskIds` is each held task's `taskId`) and the worker re-reads the plan.
  `verified_unchanged`: `{"outcome": "verified_unchanged_released", "kind":
  "verified_unchanged", "approach"}` and the run re-enters `review`
  (`verdict_gate` when `inputQuestion.judge` is `verdict_gate`), which first
  checks for a blocked task -- a plan the change left holding one is the
  `unreachable` dead end (`dead_end.detected`), never reviewed -- and then
  compares the key again, so a release with nothing changed parks again
  without a dispatch. Neither response has `judge`, `waived`, `accepted`, `cureRounds`,
  `approachesGranted` or `waiverFiles`, and `rulingFile` only when the body
  carried a `note` (above): no waiver or cure-round change is made, and
  `status.json` gets no `inputAnswer`.
- `inputQuestion.heldTasks` lists `taskId`, `title`, `petition` and `dependents`
  per held task on a `petition_hold` question (`inputQuestion.text` names both
  `amend` forms), and `taskId`, `title`, `status` and `blockedBy` per
  non-terminal task on a `verified_unchanged` one. Neither question expires
  (`expiresAt: null`, `onTimeout: "never"`).

- `waive` / `accept` name findings of `inputQuestion.findings` by id. Each
  waived finding is written to the waiver store (`<run-root>/waivers/NNN.json`:
  `clause`, finding text, judge, timestamp, the note), bound to its PRD
  clause; every finding named in neither list is accepted.
- `cureRounds` K defaults to `1` (`0` when only `approaches` is given).
  Outcomes, in order: every blocking finding waived → `"verified"` on that
  judge's verdict (on to the peer gate or finish); `K >= 1` → `"cure"`: K
  rounds are added to the CURRENT approach's allowance and the accepted
  findings are cured now, without parking again on the same findings;
  `K = 0` → `"next_approach"`: the approach is archived and the next one
  planned over the current workspace tree (no reset).
- `approaches` N (with `cureRounds` 0) grants N approaches first, for a run
  with none left.
- `note` is recorded as a ruling (the `POST /rule` store) that reaches both
  judges and planning.

`200` with the outcome record `{"outcome", "judge", "approach", "waived",
"accepted", "cureRounds", "approachesGranted", "waiverFiles", "rulingFile",
"questionId"}`
(plus `planPhase` on a phase gate's question, `trigger: "last_cure_pass"` when the question was that park's (v0.43 A.8));
when the request named a [principal](#request-headers), the record and each
waiver file it wrote also carry `principal`;
it is also emitted as the `input.answered` event and persisted as
`status.json`'s `inputAnswer` until the parked step carries it out. Refusals
change nothing: `409` when the job is finished or the run is not
`awaiting_input`, when `K = 0` and no approach is left (the message names
`--cure-rounds K>=1` and `--approaches +N`), and when `K >= 1` while an
accepted finding is `curable: false` (waive it, or take `K = 0`), and when the
answer waives every blocking finding of a final review while a petition that
review was put has no ruling (`inputQuestion.unruledPetitions`; settle the
petitioned task with `amend --waive`, `--status` or `--reopen` first, or leave a
finding unwaived -- the park stays held); `422` for an
unknown finding id, an id in both lists, a malformed count, or `approaches`
with `cureRounds >= 1`. `POST /resume` on an `awaiting_input` run is refused
with `409` naming `ralphctl answer`.

### `POST /tasks/{task_id}/undefer`
Releases a deferred task (one carrying `deferredUntil`/`deferredReason`, or
waiting only on tasks with `untilTasks`) before its time. It sits behind the control-token middleware like every mutating route.
The handler never writes `tasks.json`; it checks, queues the release and rings
the loop's wake bell. Every refusal is decided before anything is queued:

- `409` when the job has finished (`state` is `succeeded`/`failed`/`aborted`/
  `exhausted`).
- `404` when the plan has no task with that id.
- `409`, with a message saying the task is not deferred, when the task carries
  neither `deferredUntil` nor an `untilTasks` deferral (`deferredBehind`).
- Otherwise `200` with `{"undeferring": true, "taskId": ...}`.

The loop thread applies the release at its next selection boundary: at once
when the loop is parked in the deferred wait, otherwise before it selects the
next task (for example while a different task is being worked). Applying it
clears the task's deferral fields (`deferredUntil`, `deferredReason`, a
condition deferral's `deferredCondition`, and an `untilTasks` deferral's
`deferredBehind`, also removing only the `dependsOn` edges that deferral added) and emits `task.undeferred` with
`taskId`, the cleared `until` and `reason`, and `by: "operator"`, then
`task.deferral_released` with `releasedBy: "operator"`. A deferred
wait the release ends records its `deferred_wait` event with
`boundedBy: "undefer"`. A release whose task stopped being deferred before it
was applied emits nothing and changes nothing. For an `until.cmd` deferral the
loop arbitrates the queued release against a racing poll or deadline before it
commits anything: a release accepted while a poll runs beats that poll's
result, and one accepted before the deadline beats the timeout, so the task is
released once by `"operator"` and the losing trigger emits no
`task.deferral_condition_met` or `task.deferral_timed_out`. A release accepted
after the deadline loses to the timeout and is dropped, also when it is
drained at the selection boundary after another task's worker: the task is
released as `"timeout"` and no `task.undeferred` is emitted. A task's transition history
(`state.task_transition_history`) lists the release as an operator cut
(`kind: "undeferred"`, cause `operator: undeferred (was deferred until ...)`),
never as a deferral expiring.

The hub proxies this route as `POST /api/runs/<id>/tasks/<task>/undefer`. The
proxy writes nothing on the host; the engine's status and body pass through
unchanged (`404` with a `title` such as `no such task`, `409`, `503`). A `404`
whose body is the bare `{"detail": "Not Found"}` of an engine with no undefer
route is answered by the hub with a `detail` reading "this run's engine
(v0.30.0) predates undefer (0.31+); resume it on a newer image to use it". The
version comes from the run's `status.json` `engineVersion`, parsed and compared
numerically by the dotted-version helper in `ralphd.cli.versions`; the
parenthesis is omitted when `engineVersion` is absent, malformed or not older
than 0.31.0.

The hub's run payload (`GET /api/runs/<id>`) carries `undeferAvailable`, a
boolean computed with that same helper from the run's `engineVersion`: it is
`false` only for a well-formed version older than 0.31.0, and `true` for
0.31.0 and later and for an absent or malformed version. The hub page places
the Undefer button, on a deferred task's row and on the Current iteration
panel's deferred entry, only when `undeferAvailable` is `true` (and the run is
live); a run whose engine predates 0.31.0 shows no Undefer button. The page
does no version arithmetic itself.

### `POST /interrupt`
v0.25 task 028b (PRD requirement K.3/K.4, #267) reworked this: it used to
lie with a `409 "no iteration running"` the instant nothing was running,
*after* an accompanying `{"message": ...}` had already been enqueued via
`POST /steering`'s own path — the caller was told the request failed about
a message that had, in fact, landed. Now:

- While the loop is alive but idle — between iterations, in a deferred
  wait, in a backoff wait — this SIGINTs the current agent process if one
  is running (the iteration ends as `interrupted`; the loop proceeds to
  the next iteration immediately, picking up any pending steering), OR, if
  none is running, wakes the idle wait itself (the same bell a deferred
  wait and an infra-backoff wait already race their own timers against) so
  the loop re-enters its dispatch pass immediately rather than sitting out
  its bound unreachably. Both cases answer `200`, with a body that says
  which one happened: `{"interrupted": true, "target": "iteration",
  "signalled": true, "woken": false}` when a running iteration was
  signalled, `{"interrupted": true, "target": "idle", "signalled": false,
  "woken": true}` when an idle loop was woken.
- `409` is returned ONLY when the job has already finished (`state` is
  `succeeded`/`failed`/`aborted`/`exhausted`) — there is nothing left to
  interrupt, running or idle, and this is checked BEFORE any steering in
  the request body is enqueued, so a refusal never leaves an enqueued
  message behind either.

Body optional: `{"message": "..."}` — convenience combo, equivalent to
`POST /steering` then interrupt; the message is enqueued whenever the
handler does not refuse, whichever of the two 200 shapes follows.

**The hub's `now` field (task 001, #277).** `ui_server.py`'s `POST
/api/runs/<id>/steer` proxy (docs/cli.md) reads this exact route: a `now:
true` in ITS OWN request body forwards `{"message": ..., "name": ...}`
to this route rather than to `POST /steering`, passing this route's own
status code and body (including `target`) straight through with no
reshaping — a rejection (`409`, `400`, `401`) as much as a `200`; only an
unreachable run answers the hub's own `503`. `now` absent or `false`
proxies to `POST /steering` instead. The hub's `now` flag never reaches this
route's own body; it is purely a hub-side routing decision between the
two proxied targets.

Waking a loop that was parked in an **infra-backoff** wait ends that wait
early but deliberately does **not** restart the outage-budget episode clock:
that is `POST /retry`'s own meaning ("the endpoint is back — try it now", and
the only thing that emits `infra_retry_now`). An interrupt only gets the
operator's words in front of a loop that was otherwise unreachable; it
asserts nothing about the endpoint, so the episode keeps its spent budget and
its attempt count.

**Which states wake, which signal (v0.25 task 028c, PRD requirement K.6/K.7,
#267).** "A running iteration" above is phase-blind by construction
(`LoopSupervisor.interrupt()` calls `runner.interrupt()` unconditionally) --
it covers `planning`, `plan_review` and `review` exactly the same as
`worker`/`verify`/`reflect`/`steer`/`verdict_gate`, and K adds **no new
interrupt semantics for these three judging hats**: `--now`/`POST
/interrupt` against a running one of them is signalled, never routed to the
idle-wake branch, and the pre-existing cost of an interrupted attempt is
unchanged -- `plan_review`'s own #161 policy (one interrupted pass is
re-asked in place for free; a second in a row over a fresh, unworked plan
still spends a revision and re-ingests every task `pending`, exactly as
before K), `planning`'s in-place retry (`_one_planning_attempt`), and
`review`'s `review_interrupted` self-loop (requirement A, #72) are all
untouched. Only a genuinely IDLE loop -- between iterations, in a deferred
wait (K.1/K.2), or in an infra-backoff wait (K.5) -- takes the `target:
"idle"` wake branch. Both branches answer `200`; `409` is reserved for a
finished run, in every case, regardless of phase.

### `POST /pause` / `POST /resume`
Pause finishes the current iteration, then holds before the next one; resume
releases it. `POST /pause` takes an optional body `{"note": "<why>"}`.
`200 {"paused": true}` / `200 {"resumed": true}`.

`paused` is the operator's alone (v0.36 requirement A). The pause is persisted
the moment it is taken, before the loop waits on it: the operator's
`state: "paused"`, `pausedBy: "operator"` and the note as `pauseNote` (`null` when none was
given). `phase` keeps naming the phase that ran last — there is no `phase:
"paused"`. A pause never overwrites a question or a hold: pausing an
`awaiting_input` or `exhausted` run leaves its `state` alone. The `log` events
the pause emits (`paused at next iteration boundary`, then `resumed`) and
`run.paused` / `run.unpaused` are in `GET /events` and `events.jsonl`.
`POST /pause` is `409` on a finished run. `POST /resume` releases a `paused`
run (state back to `running`, `pausedBy` and `pauseNote` back to `null`);
releasing a run that was never paused is a no-op. It is refused with `409`,
naming the command that does apply, for an `awaiting_input` run (`ralphctl
answer <run>`, `POST /answer`) and for an `exhausted` run (`ralphctl resume
<run> --iterations|--timeout|--approaches +N`, for the budget that ran out).

The engine's own question is a different state (v0.18 requirement D.1/D.2,
task 036; v0.36 requirement B): when review or the peer gate rejects with a `curable: false`
blocking finding, a reviewer escalation, or the approach's cure rounds spent,
the one rejection ladder emits `operator_escalation` and parks the run —
writing `state: "awaiting_input"`, `inputQuestion` and the park's key on
`pauseReason` to status.json at
that moment, because nobody typed a command and nothing else would tell the
host the run is waiting for an answer. `paused` and `awaiting_input` are non-terminal (`state.NONTERMINAL_STATES`): a live
engine still owns the run, so no destructive action opens on it and a killed
engine leaves it dangling like any other non-terminal run. `POST /resume`
clears the fields (`state` back to `running`, `pauseReason` and `inputQuestion` back to `null`)
and leaves `approach` and `phase` alone, so the run re-enters `review` over the
same, still-unarchived approach. CLI: `ralphctl unpause <run-id>` (deliberately
named `unpause`, never `resume` — `ralphctl resume` is a different command
entirely, docs/cli.md). Hub (task 006; v0.36 requirement A.4): the run page shows an **Unpause**
button on a `paused` run (only then), via the hub's `POST
/api/runs/<id>/unpause` proxy to this SAME `/resume` route — no second unpause
mechanism — 404 for an unknown run, 409 naming `answer` / `resume --<budget>`
for an `awaiting_input` / `exhausted` run (read from its `status.json`, since an
exhausted run's engine has exited), 503 for an unreachable one, the engine's
own status code passed straight through otherwise
(docs/cli.md's `ralphctl ui` section).

**Every operator-escalation pause notifies the operator with a bounded digest,
never the raw diagnostic text** (v0.26 requirement A, #269). The escalation
pauses are review's and the peer gate's finding-bearing parks and the
commit-secret park; the parks whose message goes out through the single
best-effort park notification (`_notify_input_event`: the plan-phase gate's
park, the `petition_hold` and `verified_unchanged` parks, and every park's
reminder and timeout message) post no digest and are described at the end of
this section. When a
`notifier_url` is configured, the notification POSTed for an escalation pause is capped
at `MAX_NOTIFY_CHARS` (below the notifier's own 16,000-character cap) and
always carries the run id, `pauseReason`, `approach n of m`, blocking and
residual counts, tasks reopened and tasks inserted, spend this approach,
the hub URL (only when `hub_base_url` is configured) and the exact
command(s) that answer the park. The coverage is complete: the two
finding-bearing parks (review's and the peer gate's) list each blocking finding by id and `clause` only,
never its `evidence`; and the commit-secret park (`pauseReason:
"commit_secret"` from `worker`, `state: "awaiting_input"`) adds the hit's
`sha`, `part` and `variable` NAME, never the matched value. (A broken review
channel no longer pauses: it retries under the infra outage budget, so it
posts no escalation digest.) A pause with no review findings
channel or cure-pass preview (every reason but the two finding-bearing
ones) reads `unavailable` for blocking, residual, tasks reopened and tasks
inserted, never an invented `0`. Every pause that waits on an operator
ruling (the petition-held notice, the operator `pause()`) names both
`ralphctl rule <run> --file <ruling.md> --name <slug>` and `ralphctl
unpause <run>`, as an explicit `rule ... then unpause ...` sequence beside the
working unpause-alone alternative (the petition-held notice also names the exit from the `petition_hold`
park an unsettled adjudication raises: `ralphctl amend <run> --waive <task>`, `amend <run> <task> --status
validated|skipped` or `amend <run> <task> --reopen --file <ruling>`, then a bare `ralphctl answer <run>`);
the two finding-bearing reasons
(`awaiting_input` parks) name `ralphctl answer <run> [--waive <fid>...]
[--accept <fid>...] [--cure-rounds K] [--note-file <path>]` instead, because a
ruling alone answers nothing and a bare unpause is refused. The full
`operator_escalation.escalation` text follows the same rule: for the
finding-bearing reasons it gives the `ralphctl answer` command. The
commit-secret park's own answer command names only `ralphctl answer <run>
--secret-handled` and says a ruling does not release it. The retried delivery described next belongs to the
operator-escalation path (`_park_for_input` and `_park_for_commit_secret`): it
is retried up to 3 times with bounded backoff and an exhausted retry records
`notification.escalation_undelivered` (below). The full text lands on the
`operator_escalation` event's own `escalation` field -- except for the
commit-secret park, whose record is its `commit_secret_scan` event. The
`petition_hold` and `verified_unchanged` parks (v0.38 A.5, B.2/B.3) are not on
that path: they emit no `operator_escalation` event and post no digest. Each
sends ONE best-effort notification -- the text `run <run> is parked in
awaiting_input` and the question's own `text`, which names `ralphctl amend <run>
...` and then `ralphctl answer <run>` -- with a single POST attempt
(`max_attempts=1`), no backoff and no retry. A notifier that fails or raises
leaves the park exactly as it was; a configured notifier's failure is only a
`notification.failed` event, and `notification.escalation_undelivered` is never
emitted for these parks (so the hub's undelivered marker never shows for them).
Neither park expires, so neither has a timeout message; like every parked run
both are reminded (`input.reminder`, above).
SPEC.md §4.6.

### `POST /retry`
Wakes an infra backoff wait immediately instead of waiting for
`infraWait.nextAttemptAt`: the failed phase/iteration is retried at once and
the outage-budget **episode clock is reset** (the cumulative `waitedS` starts
from zero again, while the attempt counter — and therefore the escalating
backoff — is kept). Emits `infra_retry_now`. `200 {"retrying": true}`.
CLI: `ralphctl retry <run-id>` (docs/cli.md). Hub: the "retry now" button on
a degraded run-detail card, via the hub's `POST /api/runs/<id>/retry` proxy
(docs/cli.md's `ralphctl ui` section).

It also wakes a rate-limit wait (`rateLimitWait` under `GET /status`): the
same work re-runs at once, only the seconds actually waited extend the
deadline, and the outage budget is not involved. `infra_retry_now` then
carries `rateLimitWait`.

`409` when the run is in neither wait (`health: "ok"` / `infraWait: null` /
`rateLimitWait: null`, or the job already finished) — the problem detail says
so.
Naming: `/retry` is about a **degraded** run waiting out an endpoint outage;
`/resume` is about a **paused** run waiting for the operator. They are
independent — `/retry` never unpauses a paused run and never touches steering,
`/resume` never shortens a backoff. Design notes: `docs/architecture.md`
§10.4.

### `POST /abort`
Body: `{"reason": "..."}`. Interrupts the current iteration and terminates the job
as `aborted` (honors `onComplete` — idles or exits).

### `POST /shutdown`
Only valid when the job is finished (`succeeded|failed|aborted`); exits the
container. `409` while running — use `/abort` first.

## Runtime configuration

### `GET /config`
Effective job config (redacted — no secret values, no credential file
contents, no LLM env values):

```json
{
  "runId": "...",
  "budgets": {"iterations": 25, "maxApproaches": 3, "jobTimeoutS": 28800, "iterationTimeoutS": 2700,
              "infraStartupTimeoutS": 150.0, "infraRetryBackoffS": [2, 5, 15, 30, 60, 120, 300],
              "infraRetryBackoffMaxS": 300.0, "infraRetryMax": null, "infraOutageBudgetS": 14400.0,
              "rateLimitMaxWaitS": 86400, "rateLimitPreemptUtilization": 0.95,
              "routerTimeoutS": 60.0, "briefTimeoutS": 300.0},
  "flags": {"vigilant": false, "onComplete": "idle", "onCompleteCmd": null, "reflect": false, "peerPlanReview": false, "peerVerdictGate": false, "operatorInputNeededPause": true, "inputTimeoutMin": 60, "confirmLastCurePass": false, "preReviewGateCmd": null, "midPlanReview": false, "routeTaskSelection": true, "prdBrief": true, "deadEnd": "resolve", "deadEndSource": "default", "deadEndResolutions": 6, "deadEndResolutionsPerTask": 2},
  "contracts": {"retryMax": 2, "judgeRetryMax": 2},  // response-contract re-prompt policy, task 010; judgeRetryMax caps the judging-hat retry on a truncated or empty reply
  "model": {"model": null, "routerModel": null, "briefModel": null, "overrides": {}, "thinking": null,
             "thinkingOverrides": {}, "harnesses": {"planning": "pi", "worker": "pi"}},
  "pricing": null,                 // or the resolved host-side rate table, see below
  "priceStrategy": "none",         // "none" | "aws" — may a built-in rate table derive a cost?
  "billing": null,                 // #298: job.yaml's normalised billing block, or null
  "priceTables": {"names": [], "answers": "neither", "tables": []},  // which table may price this run, in order
  "prompts": [{"name": "planning", "source": "builtin"}, ...],
  "skills": [{"name": "...", "origin": "mounted"}, ...],
  "creds": ["github", ...],
  "llmEnvKeys": ["..."]
}
```

`model.routerModel` (`job.yaml` key `router_model`, env `RALPHD_ROUTER_MODEL`)
is the router's own model key (task 018, requirement E, #60 pillar 2): checked
after `model.overrides.router` and before falling back to `model` directly
— see `routerTimeoutS` below for the router's latency budget and
`usage.byPhase.router` for how its cost is accounted, folded in alongside the
five hat phases without ever counting as a work iteration.

`model.briefModel` (`job.yaml` key `brief_model`, env `RALPHD_BRIEF_MODEL`,
v0.40.2, SPEC §4.8) is the `brief` hat's own model key, checked before
`model.overrides.brief`; with neither set the brief hat takes the router's
whole resolution. `flags.prdBrief` (`job.yaml` key `prd_brief`, default
`true`; `ralphctl start --no-prd-brief` writes `false`) turns the PRD brief
on: before a worker, task-verify or steer prompt is built, the engine makes
sure `<run>/prd-brief.md` holds a brief of the current PRD (one side call per
PRD content, accounted as `usage.byPhase.brief`, never an iteration) and puts
it in those prompts under `## The big picture: PRD brief`. It emits
`prd_brief.generated` (`model`, `words`, `sha256`, `prd`) or, when the call
does not exit cleanly (timed out, interrupted, nonzero or missing exit code,
an in-band error) or answers with fewer than 100 words, `prd_brief.failed`
(`model`, `sha256`, `reason`, `retryable`) and the prompts go without it;
`retryable: true` means an infra-type call fault that this process asks
again at the next worker, task-verify or steer dispatch (at most three
attempts per PRD content). A run started before v0.40.2 has no `prd_brief`
key, so a resume turns the brief on.

`flags.peerPlanReview`/`flags.peerVerdictGate` (`job.yaml` keys
`peer_plan_review`/`peer_verdict_gate`, `ralphctl start --peer-plan-review`/
`--peer-verdict-gate`) are the two opt-in peer gates (task 018/020, PRD
requirements K/L, both OFF by default): the first inserts a peer model's
approval/objection between `planning` and `worker`; the second inserts a
second, blind peer's re-verification between `review`'s `verified` edge and
terminal success. Neither has a `resume` flag — like `vigilant`/`reflect`,
they are a `start`-time choice only, replayed unchanged by `job.yaml` on
every later `resume`.

`flags.midPlanReview` (`job.yaml` key `mid_plan_review`, `ralphctl start
--mid-plan-review`) is a THIRD opt-in gate (task 022, PRD requirement K.2,
#169, OFF by default): once per approach, once the declared fraction
(`loop.MID_PLAN_REVIEW_FRACTION`) of the plan has already reached
terminal-success, the engine runs one review iteration scoped to those
requirements, opening a cure task per blocking finding through the
existing cure machinery (`state.insert_cure_tasks`) — see
`midPlanReviewEpisodes` under `GET /status` above. A phased plan has no
mid-plan review (v0.43 requirement A.5): the episode is suppressed and
`mid_plan_review.suppressed_phased` is emitted once per approach, across
restarts (`midPlanReviewSuppressedPhased`), while phase and final reviews run
as usual. No `resume` equivalent, for the same reason the two peer gates
above have none.

`flags.inputTimeoutMin` (`job.yaml` key `input_timeout_min`, `ralphctl start
--input-timeout`; default 60, `0` = never) is the input timeout in minutes: how
long an `awaiting_input` run waits for `POST /answer` before the engine takes
the park's timeout outcome (v0.36 requirement E; `inputQuestion.onTimeout`).

`flags.preReviewGateCmd` (`job.yaml` key `pre_review_gate_cmd`, `ralphctl start
--pre-review-gate CMD`; default `null`, v0.43 requirement A.3) names the project's
own strict gate. The engine runs it in the workspace as the agent user once a
granted cure pass's cure tasks and replacements have settled and before the
confirmation review is dispatched. Until it ends, the pass's reopened tasks, every
sweep task, a phase review and the confirmation review are held. A cure left
`failed` with no replacement never settles: no gate runs past it and no confirmation is dispatched; the pass parks until the plan is repaired. The run emits `pre_review_gate.passed` or
`pre_review_gate.failed` with the exit status. The first failure of a pass inserts one repair task (not a review cure); once the worker completes it the engine reruns the gate in place of verify: exit 0 validates it, anything else completes it with the failure in its notes, releases the hold and puts the exit status and last 4,000 characters of output in the confirmation review's prompt under `## Pre-review gate failed`. And `status.json`'s
`preReviewGate` records each pass's episode.

`flags.confirmLastCurePass` (`job.yaml` key `confirm_last_cure_pass`, `ralphctl
start --confirm-last-cure-pass`; default `false`, v0.43 requirement A.8) asks the
operator before the last cure round: a review or peer-gate rejection at phase or
final scope that the rejection ladder would cure parks the run `awaiting_input`
with `inputQuestion.trigger: "last_cure_pass"` when exactly one round is left of
the approach's shared allowance. An otherwise-curing `POST /answer` with no
`cureRounds` (and no `approaches`) on that question, like its input timeout
(`cure_now`), starts that round and grants none; a `cureRounds` number keeps its
ordinary meaning; a waiver answer and a replan answer (`cureRounds: 0`, or
`approaches` with no rounds) keep their usual outcomes and spend no round. When a
budget change while parked left no round, the question is replaced by the
`cure_rounds_spent` park and a no-number answer is refused (`409`). No `resume`
equivalent.

`flags.deadEnd` (`job.yaml` key `dead_end`, `ralphctl start --dead-end`,
`resume --dead-end`; `resolve` by default, or `pause`) says who handles a
no-progress dead end (v0.41 A; the other kinds always park), and `flags.deadEndSource` (`default`, `template`, `flag` or
`resume`) which layer set it. With `pause`, it
behaves as on 0.40 (archive and replan).
With `resolve`, it goes to the resolver first: a plan edit that repairs the plan (once per
episode) continues the same approach, an `escalate` reply parks the run on the
`dead_end` question above, and only when nothing resolves or escalates it does
it take that 0.40 fallback. `flags.deadEndResolutions` and
`flags.deadEndResolutionsPerTask` (`job.yaml` keys `dead_end_resolutions`,
default 6, and `dead_end_resolutions_per_task`, default 2) are how many times the
resolver (v0.41 B) may be dispatched in the run and for one task; when either
is spent the next dead end escalates without dispatching it.

`flags.operatorInputNeededPause` (`job.yaml` key
`operator_input_needed_pause`, `ralphctl start
--no-operator-input-needed-pause` to disable) is task 014's pause-before-
archive gate (PRD requirement A.1, #224) — ON by default, unlike the two
peer gates above: a rejection that would otherwise archive the approach
holds instead, as an `awaiting_input` park, so an operator can answer before that spend happens. Same `start`-time-only shape as
`vigilant`/`reflect`/the two peer gates — no `resume` flag.

`model.overrides` (`model_overrides:`/`models:` in `job.yaml`) is the per-hat
model table keyed by `planning`/`worker`/`review`/`verify`/`reflect`/`router`
(`MODEL_HATS`); `model.harnesses` (`harnesses:`) is the agent harness each hat in `MODEL_HATS` runs on (`pi`, `claude-code` or `codex`); `model.thinking` is every hat's default `pi --thinking`
level and `model.thinkingOverrides` (`thinking_overrides:`) is the same
per-hat table for thinking/reasoning settings — task 007's own field, kept
separate from `model.overrides` because a model ref and its thinking setting
are two independent axes, not one merged table. Each entry is either a plain
`pi --thinking` string or a provider-shaped `{"thinking": ...}` /
`{"effort": ...}` object; `engine.tiers.resolve_bundle` and
`JobConfig.bundle_for` are the one place both tables are read together into
a hat's `(model, thinking)` bundle (§3.5, §4).

The infra-fault (LLM endpoint/network outage) budgets, all settable in
`job.yaml` and via env:

| Field | `job.yaml` key / env | Default | Meaning |
|-------|----------------------|---------|---------|
| `infraStartupTimeoutS` | `infra_startup_timeout_s` / `RALPHD_INFRA_STARTUP_TIMEOUT` | `150.0` | how long an iteration may run with zero observed LLM traffic before it is killed as an infra fault. The window is re-armed while the agent process is provably still consuming CPU (starved by a contended host rather than hung), so the kill lands on a *blocked* child and never on a slow cold start; the iteration timeout still bounds a silent child that spins |
| `infraRetryBackoffS` | `infra_retry_backoff_s` / `RALPHD_INFRA_RETRY_BACKOFF_S` (`"s1,s2,..."`) | `[2, 5, 15, 30, 60, 120, 300]` | escalating wait between retries of the same phase/iteration; the last value repeats for further attempts |
| `infraRetryBackoffMaxS` | `infra_retry_backoff_max_s` / `RALPHD_INFRA_RETRY_BACKOFF_MAX_S` | `300.0` | cap on a single backoff wait (clamps the repeating tail) |
| `infraRetryMax` | `infra_retry_max` / `RALPHD_INFRA_RETRY_MAX` | `null` | optional attempt cap, **honoured only when set explicitly**; `null` means no cap — retry for as long as the outage budget allows |
| `infraOutageBudgetS` | `infra_outage_budget_s` / `RALPHD_INFRA_OUTAGE_BUDGET_S` | `14400.0` (4h) | wall-clock budget for one fault episode: retries continue while the cumulative wait stays under it; the episode resets on any successful iteration. The post-terminal `reflect` iteration gets `min(this, 300s)` — the job is already over, so a still-dead endpoint must not hold the container open for hours (a `reflect_infra_delay` event covers the wait before its first attempt) |
| `rateLimitMaxWaitS` | `rate_limit_max_wait_s` | `86400` (1 day) | the ceiling on the run's total rate-limit waiting: a rate-limit wait that would pass it does not start, and the run ends `failed` with the rate-limit-ceiling `ending`; `ralphctl resume <run> --rate-limit-wait +N` raises it and resumes the run, whose new engine process starts the count from zero. Changeable in flight with `PATCH /config/budget` `rateLimitMaxWaitS` |
| `rateLimitPreemptUtilization` | `rate_limit_preempt_utilization` | `0.95` | a `claude-code` iteration does not start while that harness's last rate-limit report is `allowed_warning` at or above this utilization (0–1); the loop waits for that window's reset first (a `rate_limit_wait_started` with `reason: "preempt"`). A run with no report, and a pi hat, never wait here |
| `routerTimeoutS` | `router_timeout_s` / `RALPHD_ROUTER_TIMEOUT_S` | `60.0` | task 018 (requirement E): the wall-clock cap on a single router call (`engine.router.decide`, via `LoopSupervisor._ask_router`, model resolved from `model.routerModel`/`router_model` — see above) — a hung router call cannot stall the loop; a timeout counts as one failed attempt against `contracts.retryMax`, then the declared fallback edge is taken |
| `briefTimeoutS` | `brief_timeout_s` / `RALPHD_BRIEF_TIMEOUT_S` | `300.0` | v0.40.2 (SPEC §4.8): the wall-clock cap on the `brief` hat's one side call that writes the PRD brief; a timeout is a failed brief (`prd_brief.failed`), and the prompts go without it |

`contracts.retryMax` (`contract_retry_max` / `RALPHD_CONTRACT_RETRY_MAX`, default
`2`) is how many re-prompts a hat gets after its first attempt before a
malformed, absent or wrong-shape response contract payload (task 010, see
`engine/contract_enforcement.py`) is scored as one agent-fault iteration
against the budget — `retryMax + 1` total attempts, each failed one logged to
`events.jsonl` (`contract.violation`) the moment it happens, with a final
`contract.agent_fault` if none of them validate.

`contracts.judgeRetryMax` (`judge_retry_max` / `RALPHD_JUDGE_RETRY_MAX`,
default `2`; `0` disables it; a negative or non-integer value is refused) caps
the fresh, uncharged re-dispatches a judging hat gets when its reply was cut off
by the provider (`faultClass: "output_truncated"`): the peer `verdict_gate` hat,
and the `review` hat; both also retry a reply that was empty after the
contract ladder. Each retry emits a
`verdict_gate.retry` or `review.retry` event
(`hat`, `attempt`, `cap`, `reason` of `"output_truncated"` or `"empty_reply"`; review's also its two contract-fault reasons, and a phase judge's `"judge_crashed"` or `"judge_timed_out"`),
runs with the bounded-budget wording of `prompts/judge_retry.md` and one
thinking step lower, and is refunded through `iterationsRefunded.infra`. When
every retry also fails, nothing is rejected: the fault is an infra fault
under the unchanged outage budget (v0.36 requirement F.3).
`gateRejectionEnding` reads `"no_verdict_output_truncated"`, a
`verdict_gate.no_verdict` or `review.no_verdict` event is emitted (a plan
phase's judges also take this route for a reply the contract ladder left
unreadable: `reason` `"unparseable_reply"` for the phase-scoped peer gate,
`"unreadable_verdict"` or `"unusable_findings"` for the phase review; a phase
judge the engine cut short by a crash (a death by signal included) or by the
engine's own timeout reads `"judge_crashed"` or `"judge_timed_out"` after its
`judge_retry_max` retries; only an operator `POST /interrupt` that reached the
iteration, or an abort, keeps the review-interrupted handling),
and an
`infra_retry` event (`judgeFault: true`) starts an ordinary infra backoff
(`health: "degraded"`, `infraWait`, woken early by `POST /retry`); after it
the hat that had no verdict is dispatched again as a fresh first attempt.
Once the outage budget is spent the run ends `failed` with verdict
`unreviewed`, resumable with `ralphctl resume`. The same route, after the
same `judge_retry_max` retries (`review.retry` with that `reason`), serves a
review whose contract ladder is exhausted over an unreadable verdict claim
or an unusable findings channel, with a `review.contract_fault` event whose
`guard` names which (SPEC.md §5.2's identifier table spells both guards).

Each of those re-prompts is itself the uncharged contract-repair channel,
`LoopSupervisor._ask_contract_fix()` (task 001 requirement B, task 004) --
built directly on `_ask_router`'s own precedent above, so it is uncounted as work the
same way and for the same reason (its cost still counts into the repaired hat's and
`total`'s spend counters and is held to their caps): no iteration slot, no `iterations_used`
increment, no `meta.json` (`loop.py` never calls `_run_iteration_once` or
touches `self.iterations_used` from inside it). It states the validation
errors verbatim and asks ONLY for the corrected final payload, never the
hat's own task prompt again. Each call gets its own transcript under
`artifacts/contract/NNNN.jsonl` (a plain counter, `loop.py:2963-2966`, not an
iteration directory), and its usage folds into `usage.byPhase["contract"]`
(`loop.py:2982`) -- kept out of `"router"`'s bucket because the two
uncharged channels answer structurally different questions (which edge to
take, versus what the corrected payload is), so a run's cost stays
auditable even for the calls that never cost an iteration. The re-ask runs
on the offending hat's own model (`self.cfg.model_for(hat)`), never a fixed
`"contract"` lookup, so the repair stays inside the tier that made the
mistake.

`creds` lists credential *names* only (no values, no sizes here — see
`GET /config/creds` for that); `llmEnvKeys` lists the *names* of any env
overrides set via `PUT /config/llm`, never their values.

`pricing` is the optional host-side rate table (`pricing` in `job.yaml` /
`RALPHD_PRICING` as JSON, normally inlined from `<registry>/config.yaml` by
`ralphctl start` — see `docs/cli.md`), reported as resolved so an operator can
see which rates produced a derived cost:

```json
{"table": "operator map",
 "models": {"openai/gpt-5": {"input": 1.25, "output": 10.0, "cacheRead": 0.125, "cacheWrite": 1.25}},
 "aliases": {"aigw-openai/*": "openai/*"},
 "free": ["ollama/*"]}
```

Rates are USD per **million** tokens keyed like the usage counters; an absent
cache rate falls back to the `input` rate (never to a silent `$0`). Aliases map
gateway-local model ids onto canonical ones (`"aigw-openai/*": "openai/*"`
keeps the tail). `free` lists model-id patterns the operator **declares** cost
nothing (matched with the same rules, after aliasing) — the only way a `$0` over
billable tokens is believed rather than treated as an implausible zero. The
default is `null` — no map, and unpriced traffic then stays
`unknown` rather than being guessed at. A configured map is consulted **only**
when the provider quoted no price, and its output is published separately as
`costDerivedUSD` (see the usage contract above).

`priceStrategy` (v0.6, #14) is the separate switch for the **built-in** rate
tables ralphd ships (currently `aws`, the Bedrock table in
`src/ralphd/engine/pricing_aws.py`):

| Value | Meaning |
|-------|---------|
| `"none"` (default) | no built-in table is consulted; a route the provider did not price stays `unknown`/`unavailable` |
| `"aws"` | the built-in AWS Bedrock table may price an unquoted route, published as `costDerivedUSD` (`~$0.45 derived`), never as `costUSD` |

Set it in `job.yaml` (`price_strategy`), per run via `RALPHD_PRICE_STRATEGY`,
in an LLM profile (`price_strategy:`, see `docs/llm-profiles.md`), registry-wide
with `ralphctl config set price_strategy aws`, or per job with `ralphctl start
--price-strategy aws` (which persists it into the run's `job.yaml`, so a later
`resume` uses the same strategy). An operator `pricing:` map is independent of
this knob and always applies. The reported value is always the **effective**
one: an unrecognised configured value degrades to `"none"` (with a warning in
the engine log) rather than failing the job, so what this field says is what
the run actually does.

`billing` (#298, v0.32.1) is job.yaml's `billing` block as the engine uses
it: `{"payer", "basis", "profile", "harness", "subscription_payer"}`, written
by `ralphctl start` (docs/cli.md) and `null` for a run without one (every run
started before 0.32.1, and `--llm none`), which is never payer-stamped. Like
`priceStrategy` it is the **effective** value: a hand-edited block with a bad
`basis` or a blank `payer` is repaired (with a warning in the engine log) to
`metered` or the profile name, a `claude-code` profile's basis is always
`subscription` unless its default model is mapped by its `anthropic_compatible`
block (E.6, which keeps that block's basis), and only a value that is not a mapping at all degrades to
`null`.

`priceTables` (v0.6, #14) answers *which* table may produce a rate for this
run, before any money is derived — the operator map, the built-in AWS table,
both (in the order they are consulted) or neither:

```json
{"names": ["operator map", "builtin-aws-bedrock"],
 "answers": "operator map, then builtin-aws-bedrock",
 "tables": [{"name": "operator map", "models": 2, "aliases": 1, "free": 0},
            {"name": "builtin-aws-bedrock", "asOf": "2026-08-20", "asOfValid": true,
             "ageDays": 12, "staleAfterDays": 180, "stale": false, "models": 114,
             "aliases": 456, "source": "...", "refresh": "..."}]}
```

The order is precedence: the operator's `pricing:` map is always consulted
first, so a rate an operator typed for *their* gateway wins over a shipped
table's idea of the same model id, and exactly one table prices any given
message (never a sum or an average of both). `answers` is the one human string
surfaces use; `"neither"` means nothing can price this run's routes, which is
why an unpriced cost then reads `unavailable`. The built-in entry carries its
own as-of date and staleness so an operator can decide how much to trust a
derived number (see "Built-in AWS Bedrock rate table" in `docs/cli.md`).

### `PATCH /config/budget`
Raises (or lowers) the **iteration budget of a running job** without restarting
the container. Body:

```json
{"iterations": "+10"}   // relative top-up: current budget + 10
{"iterations": 40}      // absolute new budget
```

Same two forms as `ralphctl resume --iterations` (`"+N"` relative, a bare
integer absolute — so a bare `-5` is an *absolute* -5 and is rejected, never a
decrement; lower a budget by passing the absolute value you want).
`200 {"iterations": 40, "previous": 25, "iterationsUsed": 17}`.

The new value is live at the next iteration boundary (the loop re-reads it on
every turn — a job parked at `iterationsUsed == iterationsBudget` keeps going
after a top-up) and is immediately visible in `GET /status`
(`iterationsBudget`) and `GET /config` (`budgets.iterations`). Every accepted
change emits a `budget_changed` audit event, which carries `principal` when the
request named one in [`X-Ralphd-Principal`](#request-headers).

Rejections carry a problem detail and change nothing:

| Status | When |
|--------|------|
| `422 iterations required` | no body, or no `iterations` key |
| `422 invalid iterations` | not an integer or `"+N"` string (`"abc"`, `12.5`, `[10]`), an absolute value below `1`, or a negative relative top-up |
| `409 budget below iterations used` | the resulting budget is below `status.iterationsUsed` (the *charged* count — infra-refunded retries are not charged); setting it *equal* is allowed and simply stops the run at the current boundary |
| `409 job finished` | terminal run — bump the budget with `ralphctl resume <run-id> --iterations +N`, which starts a fresh container over the run dir |

This is a change to the **live engine only**: `/config` is a read-only mount, so
the engine never rewrites `job.yaml`. A resumed container reads `job.yaml`
again, so use `resume --iterations +N` when the new budget has to survive a
restart.

Task 010 (v0.27 requirement C.3): the SAME route also accepts a fifth key,
`curePassCeiling` (`{"curePassCeiling": "+1"}` / `{"curePassCeiling": 5}`,
the operator front-end is `ralphctl budget <run-id> --cure-passes +N|N`),
setting the CURRENT approach's cure-round allowance, which both cure
channels (`curePasses`/`gateCurePasses`, below) draw on together: cure
rounds are counted per approach (v0.36 requirement C.2). The top-up is
recorded under `cureRoundTopUps` for that approach only; a later approach
starts at `cure_pass_ceiling`. Same `"+N"`/absolute grammar; `409 cure pass
ceiling below cure passes used` when the resolved value is below the rounds
the current approach has already spent — the same shape as the `iterations`
409 above, worded for this knob. Like `iterations`, it persists across a
resume: it is written to `status.json` and read back from disk.

The route also accepts `rateLimitMaxWaitS` (`{"rateLimitMaxWaitS": "+3600"}` /
`{"rateLimitMaxWaitS": 172800}`, seconds; the operator front-end is `ralphctl
budget <run-id> --rate-limit-wait +N|N`), the ceiling on the run's total
rate-limit waiting (`rate_limit_max_wait_s`). Same grammar; `422 invalid
rateLimitMaxWaitS` when it does not parse. The response carries
`rateLimitMaxWaitS` and `previousRateLimitMaxWaitS`. It is read before the next
rate-limit wait, written to `status.json` as `rateLimitMaxWaitS`, and persists
across a resume like `curePassCeiling` (seeded from `max(status.json's
rateLimitMaxWaitS, job.yaml's rate_limit_max_wait_s)`).

It also accepts `inputTimeoutMin` (`{"inputTimeoutMin": "+30"}` /
`{"inputTimeoutMin": 0}`; the operator front-end is `ralphctl budget <run-id>
--input-timeout N|+N`), the input timeout in minutes (v0.36 requirement E.1;
`0` = never, so a bare `0` is accepted here and nowhere else). `422 invalid
inputTimeoutMin` when it does not parse; the response carries `inputTimeoutMin`
and `previousInputTimeoutMin`. A run already `awaiting_input` has its
`inputQuestion.expiresAt` moved to `parkedAt` plus the new timeout (`null` for
`0`). The engine cannot write the read-only job.yaml, so `ralphctl budget`
writes `input_timeout_min` to the run's job.yaml after a successful request;
a bare API client that wants the value to survive a resume does the same.

It also accepts `spendCaps` (v0.39, #321; the operator front-end is `ralphctl
budget <run-id> --spend HAT=+USD|USD|none` and `--spend-approach`):
`{"spendCaps": {"overall": ["review=+5"], "per_approach": ["total=none"]}}`,
each level a list of `HAT=+USD` (top up), `HAT=USD` (set) or `HAT=0`/`HAT=none`
(remove) specs; `HAT` may also be a provider name (v0.40, #325), e.g.
`"aigw-openai=+5"`, where a set or top-up overrides an entry from the registry,
a template or a `start` flag and `=0`/`=none` removes the entry from that level.
`422 invalid spendCaps` for an unknown level or hat, a provider no lineup model is
on, whether the spec sets, tops up or removes it, so an inert registry or template
cap on an unused provider cannot be removed here (the message lists the providers
in use, each with the hats on it), a provider
set or topped up while a lineup model on it has no price in the pricing chain (the
message names the provider and each hat and model; each set or top-up is judged as
written, so `anthropic=+6` followed by `anthropic=none` in the same request is refused
when `anthropic=+6` alone would be), a non-positive amount or a top-up of
a cap the run does not have, changing nothing. A request whose `spendCaps` names a provider
(any entry whose key is a provider, whether it sets, tops up or removes) is decided before
any knob in the request is applied: a request that carries `iterations` (or any other
budget) beside a refused provider entry changes no budget and emits no
`budget_changed` event. A request with only hat and `total` entries keeps 0.39's order,
status and side effects: its `spendCaps` are decided where they are applied, after the
other knobs in the request, so a refusal there answers 422 with the earlier knobs already
applied and their `budget_changed` events emitted. A valid combined request applies both and emits one event
per changed field. The response carries `spendCaps` (the caps after the change, each entry
`{usd, source}` with source `budget` for what the request touched) and
`previousSpendCaps`; the engine applies them at the next dispatch boundary.
Like `inputTimeoutMin` the engine cannot write the read-only job.yaml:
`ralphctl budget` writes the result to `spend_caps` there, which is what a resume
reads. The audit event is `budget_changed` with `field: "spendCaps"`.

### Prompts — override + listing

| Method & path | Body / response |
|---------------|-----------------|
| `GET /config/prompts` | list: `{"name": ..., "source": ...}` for every phase (`planning`, `worker`, `review`, `task-verify`); `source` is `builtin` / `mounted` (`/config/prompts/{name}.md`) / `api` (after a `PUT`) |
| `PUT /config/prompts/{name}` | `text/markdown` body. Replaces a phase prompt override; `name` must be one of the four phase names above, else `422`; `204` on success. Effective next iteration that builds this phase's prompt. Gated by `control_token` (see "Two independent gates" above) unconditionally on any run `ralphctl` started or resumed, and `PiRunner` strips `RALPHD_CONTROL_TOKEN` from a spawned iteration's own environment (task 003/#62, requirement A) — so no phase's agent process can ever call this route itself; it is, in practice, host-only. |

### Skills — full CRUD

| Method & path | Body / response |
|---------------|-----------------|
| `GET /config/skills` | list: name, origin (`mounted` / `api`), file count |
| `GET /config/skills/{name}` | `application/x-tar` — the skill directory |
| `PUT /config/skills/{name}` | `application/x-tar` — a skill directory (must contain `SKILL.md`); unpacked, visible next iteration; `204` |
| `DELETE /config/skills/{name}` | removes the skill (mounted or api-added); `204`, `404` if absent |

### Credentials — full CRUD (env-file convention)

Credential files follow the env-file convention (see architecture §5): each
`{name}.env` is `KEY=value` lines placed at `~/.creds/{name}.env` (0600) inside
the container; prompts tell the agent to source the file it needs. **Read-back is
allowed by design**: the API bearer token is defined as equivalent to holding the
job's credentials — protect the token, not individual routes.

| Method & path | Body / response |
|---------------|-----------------|
| `GET /config/creds` | list: name, size, mtime — no values |
| `GET /config/creds/{name}` | `text/plain` — the file contents |
| `PUT /config/creds/{name}` | `text/plain` env-file body → `~/.creds/{name}.env` (0600); recognized extras (`gitconfig`, `netrc`, `ssh/`) get conventional re-placement; `204` |
| `DELETE /config/creds/{name}` | removes the file from `~/.creds/`; `204` |

**`kind`.** Every route above takes an optional `kind` query parameter, `env`
(the default, a secret file whose values are scrubbed) or `vars` (a non-secret
`{name}.vars` file whose values are never scrubbed). `PUT /config/creds/{name}?kind=vars`
writes the body to `~/.creds/{name}.vars` (0600), `DELETE ...?kind=vars` removes
that file (a `404` when no such `vars` entry exists, a mounted one is
tombstoned like an `.env`), and `GET` / the list read the `vars` entries only.
The two kinds are independent: `ci.env` and `ci.vars` coexist, and deleting one
leaves the other. Without `kind` every route behaves exactly as before. Any
other `kind` value is `422` and changes nothing.

Changes to skills and creds take effect at the next iteration (prompts embed the
current inventory at iteration start). Credential values never appear in
`/run`, events, or engine logs.

### `PUT /config/llm`
Body: `{"env": {"KEY": "value", ...}, "pi": { ...models.json fragment... }}`.
Replaces the LLM endpoint configuration; the engine re-merges pi settings and
applies env to subsequent iterations. Mid-run endpoint/key rotation, called
directly: there is no `ralphctl llm set` wrapper in v0.6 (docs/cli.md). `204`.

## Versioning

`GET /version` → `{"ralphd": "0.45.0", "api": 1}` — the package version and the
API contract version (`ralphd.API_VERSION`), and nothing else: the engine does
not report pi's version here (`GET /iterations` reports the model each iteration
actually used, which is the version-shaped question operators ask). Breaking API
changes bump `api`. Nothing enforces that yet — `ralphctl` does **not** call this
route or compare versions on connect in v0.6; it is published for operators and
other clients to check.
