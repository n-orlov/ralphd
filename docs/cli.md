# ralphctl — CLI Reference

`ralphctl` is the single entry point for operating ralphd jobs. It is designed to be
driven by a **human at a terminal or by an AI agent** — hence:

- every command supports `--json` for machine-readable output (stable schema);
  default output is human-oriented tables/text
- exit codes are meaningful and documented per command
- no command is interactive unless explicitly marked; the one that is (`rm`)
  takes `--yes`, and every prompt is skipped when stdout is not a TTY
- all state is derivable from `~/.ralphd/` + the container APIs; there is no hidden
  session state

Install: the distribution is **`ralphd`** (it provides the `ralphctl` console
script, plus `ralphd-engine` for the in-container engine) and is not on PyPI in
v0.6 — install it from a checkout with `pipx install .` (or `pip install -e .`
for development). Requires a working `docker` CLI (or `podman` with
`RALPHD_DOCKER=podman`).

## Quick start

```bash
# Run a job against an existing checkout, forwarding the host's LLM config
ralphctl start --prd ./feature.md --workspace ~/src/widget --llm host

# Watch it
ralphctl watch brisk-otter-1408

# Nudge it
ralphctl steer brisk-otter-1408 "Skip the docs task; focus on tests"

# Collect results when done (container exits by default; add --on-complete idle to keep it up for debugging)
ralphctl status brisk-otter-1408
ralphctl artifacts brisk-otter-1408 pull ./out/
ralphctl stop brisk-otter-1408
```

## Global flags

Two, and only two — everything else belongs to a subcommand:

| Flag | Meaning |
|------|---------|
| `--json` | machine-readable output on stdout, logs to stderr |
| `--version` | print the ralphd version and exit |

There is no global `--registry`, `--quiet` or `--yes`: point ralphctl at another
registry with the `RALPHD_REGISTRY` environment variable, and see `rm --yes`
for the one confirmation prompt.

A run id that is absolute or has a `..` component is a usage error, refused
before a path of a run is opened (`on-event` exits `3`, as for any name that is
no run).

Global exit codes: `0` success · `1` generic error · `2` usage error ·
`3` run not found · `4` container/API unreachable · `5` operation invalid in
current job state · `130` follow interrupted by Ctrl+C (see `logs -f` below).

## Correlation id

Set `RALPHD_CORRELATION_ID` to trace what a command does in a run's events.
`ralphctl` then sends it as
[`X-Ralphd-Correlation-Id`](api.md#request-headers) with every request to a
run's engine, event and log streams and liveness probes included. The value is
1 to 128 characters from `A-Z a-z 0-9 . _ : -`; any other value, the empty one
included, ends every command with exit `2` before it does anything. It is not
passed into the job.

The hub ([`ralphctl ui`](#ralphctl-ui---port-n---bind-addr)) does not send its own environment's
value. Its requests to an engine carry the header its own caller sent, and
none when the caller sent none.

## Principal

Set `RALPHD_PRINCIPAL` to name who runs a command. `ralphctl` then sends it as
[`X-Ralphd-Principal`](api.md#request-headers) with every mutating request to a
run's engine, and stamps the same name on the records it writes itself. It is a
name, not a credential. The value is 1 to 128 characters of printable ASCII
with no leading or trailing space; any other value, the empty one included,
ends every command with exit `2` before it does anything. It is not passed into
the job (`--env`, `--llm-env` and `--forward-env` do not pass it on either),
and the hub started by [`ralphctl ui`](#ralphctl-ui---port-n---bind-addr)
sends none.

Two records are written on the host, and without the variable neither gets
anything new:

- **Budget.** A [`budget`](#ralphctl-budget-run-id-nn) that writes `job.yaml`
  (spend caps, the input timeout) and a `resume` with a budget flag each add one
  entry per command to the list `budget_changes` there:
  `{at, principal, via, keys}`, where `via` is `budget` or `resume` and `keys`
  are the `job.yaml` keys that command wrote (`iterations`, `max_approaches`,
  `job_timeout_s`, `iteration_timeout_s`, `rate_limit_max_wait_s`,
  `input_timeout_min`, `spend_caps`). A live change that writes no `job.yaml`
  key is recorded by the engine's `budget_changed` events alone.
- **Amendment.** Each ruling [`amend`](#ralphctl-amend-run-id-task-id-text)
  records (a replacement, `--clause`, `--waive`, `--status`, `--wave`, `--reopen`) has a
  `principal:` header line, which `--repoint` keeps.

## Reaching a run's engine

`ralphctl` takes the address of a run's engine from the run's
[endpoint record](#the-endpoint-record), which the host writes and the job
cannot. It does not use the `apiUrl` of the run's `host.json`, which is there
for people and for older tools. It follows no redirect: a `3xx` answer is an
error answer. Your proxy settings apply as usual.

A run can be without a usable record. The reason is **missing** (there is none:
a run from before the record that was not resumed since, or a launch that could
not write it), **invalid** (the record or the run's `namespace.json` cannot be
used) or **stale** (`namespace.json` does not name the record's container, as
after a `resume` by an older `ralphctl`). Then no request is made and no token is
read, and each command does what its kind does:

| command | without a usable endpoint record |
|---|---|
| changes the run (`abort`, `pause`, `budget`, `steer`, `answer`, ...) | exits `4`. The message gives the reason and `ralphctl repair <run-id> --record-address` |
| reads and can fall back to the run's files (`status`, `tasks`, `logs`, `steer --list`) | shows what the files say, and gives the reason in one line on stderr |
| reads and cannot (`skills ls`, `creds ls`, `prompts ls`, ...) | exits `4` with the same message |
| follows (`logs -f`, `watch`) | as when nothing answers, with the reason: `logs -f` prints the [on-disk snapshot](#ralphctl-logs-run-id--nf--ralphctl-logsf-run-id) and `watch` exits `4` |
| `stop`, `rm --force` | keep their checks, send neither the abort nor the shutdown request, and remove the container |
| records on disk and then tells the engine (`amend`) | records the ruling as ever; only the call is left out |

[`ralphctl repair <run-id> --record-address`](#record-address) writes the record
of a running job.

[`ralphctl ui`](#ralphctl-ui---port-n---bind-addr) takes the address from the
same record and follows no redirect either. For a run without a usable record it
sends no request and reads no token: its reads answer as for an unreachable API,
and a route that passes a request on to the engine (`steer`, `retry`, `undefer`,
`unpause`, `rule`, `answer`) gives its answer for an unreachable API, with the
reason and the `repair` command in the message.

## Installations and the label prefix

Two settings make an installation:

| setting | environment | `<registry>/config.yaml` | default |
|---|---|---|---|
| state directory (the registry) | `RALPHD_REGISTRY` | none: this directory holds the file | `~/.ralphd` |
| label prefix | `RALPHD_LABEL_PREFIX` | `label_prefix` | `ralphd` |

The environment wins over the file. `label_prefix` is edited in `config.yaml`
directly; `ralphctl config set` has no key for it. A prefix is 1 to 32
characters: a lower-case letter first, then lower-case letters, digits, `_` or
`.`, ending in a letter or digit. A hyphen is not allowed, so
`<prefix>-<run-id>` reads only one way. An invalid value ends every command
with exit `2`, naming the setting.

The prefix names the job container `<prefix>-<run-id>` and its labels
`<prefix>.run` and `<prefix>.role`, and it labels `llm test`'s container
`<prefix>.llm-test`. Where this document writes `ralphd-<run-id>`, `ralphd.run`,
`ralphd.role` or `ralphd.reap`, it writes the default; a sentence that means the
literal name `ralphd-<run-id>` under any prefix says so. Under another prefix the job container
also gets `RALPHD_RUN_LABEL_PREFIX`, which the engine's end-of-run reap reads,
and empty `ralphd.run` and `ralphd.role` labels, so that labels its image may
carry do not make it the default installation's. That variable is not the
setting: a `ralphctl` running inside a job uses the default unless it is given
its own.

**A run keeps its prefix.** `start` records it for every run in the run's config
directory, `<registry>/configs/<run>/namespace.json`, as
`{"labelPrefix": …, "containerId": …}`. The job can read that directory and not
write it. The record is written before the callbacks are registered and before
`docker run`, with `containerId: null`, and then holds the id that
`docker run --cidfile` wrote; `resume` records the new container's id and
launches under the recorded prefix, whatever the setting is by then. Beside it,
`docker-reap.json` holds the run's [`docker_reap`](#docker-reap) setting. A run
started by an older version has neither file and is read as `ralphd` while the
installation's prefix is `ralphd`; its `resume` then writes both. A run with a
`docker-reap.json` and no `namespace.json` has lost its prefix. For such a run,
and for an older run under another prefix, `stop`, `rm`, `resume` and the hub's
delete go ahead only if a container with the literal name `ralphd-<run-id>` exists and passes the
[owner check](#owner-check), and then write the record. Otherwise they exit `5`
before they change anything, also when the container is gone, and name the
record to write and its content. A `namespace.json` that cannot be read or
holds an invalid prefix refuses the same way under any setting.

<a id="recorded-prefix"></a>**The commands that look at a run** use its
recorded prefix too: `runs`, `logs`, `watch`, `status` with its sibling count,
`doctor`, `repair`, and the looks for a live engine of `suggestions apply` and
`budget --spend`. `doctor` looks for stray containers under the installation's
own prefix only. For a run whose prefix is not known, these commands name the
missing record, where it belongs and what to write there (on stderr; `doctor`
in its report, under `unknownPrefixRuns` in `--json`; `repair` among its
issues), and ask docker nothing about that run. `status` then reports no
`liveSiblings` and no dangling container, `budget` asks the run's engine
instead of recording offline, `suggestions apply` does not count the run as
live, and `repair --set-state` and `--env` exit `5`, since the run may be live.
Automatic resume (`doctor --fix`) replaces a container, so it takes such a run
up when a container with the literal name `ralphd-<run-id>` exists, has exited and passes the owner check.

<a id="docker-reap"></a>**`docker_reap`** is one of `caller` (the default),
`all` or `all-but-kept`. `start` takes `--docker-reap`, else `docker_reap` in
`<registry>/config.yaml` (edited by hand, like `label_prefix`), else `caller`,
and records it for every run, with docker access or without. `resume` keeps the
recorded value unless it is given `--docker-reap`, never reads the registry's
file for it, and resumes a run from before the record as `caller`. Another value
exits `2` before anything is created. A `docker-reap.json` that cannot be used
refuses a bare `resume` with exit `2`; `--docker-reap` settles it. With docker
access, the labelling proxy of the job image marks each container the job
creates `<prefix>.reap=yes` or `no` by this value, and no reap removes one marked
`no`.

<a id="changes-by-default"></a>By default a run reaps what it reaped before: for
a user who sets nothing, no command and no end of a run removes a container that
it left alone. What does change for that user:

- containers show up to three more labels, and events of the docker proxy appear
  in a run with docker access;
- a container whose image the proxy could not inspect, and whose creator did not
  send the labels itself, is kept even if the image carries them;
- a `<prefix>.run` with another run's id is replaced by this run's. A
  `ralphctl` running inside a job therefore needs its own label prefix to manage
  runs of its own;
- your own script that removes by the run label, or by both labels, now finds
  more containers;
- a container that an agent, or its image, labelled with the role `job` has an
  empty role instead;
- a container that already carried a label named `<prefix>.reap` with the value
  `no` is no longer reaped;
- `rm` and `doctor` name containers that are kept, and an image without the
  proxy gives a warning;
- new refusals. The proxy answers `400` to requests that no docker client sends
  (a create body that is not a JSON object, `Labels` of another type, a field
  given twice, a request target that is not a path, a create route spelled with
  percent-encoding, contradictory framing headers), `413` to a create body over
  16 MiB, and, under `all` and `all-but-kept` only, `403` to a create route that
  it cannot label. `start` and `resume` with docker access exit `2` for an image
  without the proxy where its labels are needed, and the engine exits `6` when
  the proxy does not come up.

**One state directory is one installation.** Two installations on one host need
different state directories **and** different prefixes, for example a
standalone ralphd with nothing set and a second one for a worker:

```bash
ralphctl start --prd task.md --run-id nightly        # container ralphd-nightly

export RALPHD_REGISTRY=~/.ralphd-worker RALPHD_LABEL_PREFIX=worker
ralphctl start --prd task.md --run-id nightly        # container worker-nightly
```

A prefix belongs to one installation until the last container that carries it
is gone, siblings included. That holds for a prefix it used earlier, too.

**Images are shared** between installations: their tags are derived from their
content, and `ralphctl` never removes them. A container inherits its image's
labels, so an image that installations share must not carry the run or role
label (`<prefix>.run`, `<prefix>.role`) of a prefix other than `ralphd`.

<a id="owner-check"></a>**The owner check.** No command acts on a job container
that is provably another installation's. Before `stop`, `stop --force`, `rm`,
`rm --force`, `resume` (automatic resume included) or the hub's delete stops,
removes or replaces one, it inspects the container under the run's name once,
before any call to the engine or any write, and then acts on the id it
inspected. The container passes if its label `<prefix>.run` holds the run's id
**and** either its id is the one recorded in `namespace.json`, or the source of
its bind at `/run/ralphd` is this registry's directory for the run (the same
string or the same directory, so a symlinked registry passes). Otherwise the
command exits `5` (`409` from the hub) with a message naming the container and
changes nothing. No container means there is nothing to check; if docker cannot
answer, nothing is removed. `repair` removes no container, and refuses (exit
`5`) a run whose container name another installation holds.

`start` removes no container whose name it clashes with. When the port it chose
is taken and it retries, it removes only the container the failed attempt
created, by the id docker wrote to that attempt's own, fresh container id file;
without an id it removes nothing.

<a id="reap-check"></a>**The reap by label.** `stop`, `rm` and the hub's delete
also remove every container that carries `<prefix>.run=<run-id>`. Those labelled
`<prefix>.reap=no` are left out, as the engine's reap at the end of a run leaves
them; `rm` names each one it leaves (`left container <id> (<name>)`, and
`keptContainers` in `--json`). Each remaining one with the role `job` must pass
the owner check too, or the whole command refuses (exit `5`, `409` from the hub)
before it calls the engine, writes or removes anything. It refuses in the same
way when docker cannot list the run's containers. The reap itself lists the
containers again and checks them all before it removes the first: if a container
with the role `job` that fails the check has turned up meanwhile, the command
ends with the same exit code, none of the listed containers is removed, and `rm`
and the hub's delete keep the run. Only the run's own job container, which
passed its check, may be gone by then.

<a id="removal-order"></a>**The order of a removal** (`rm`, `rm --force`, the
hub's delete): the checks above; the job container's teardown, or the reap alone
when there is no job container; the docker proxy's socket directory; the run
directory and the config directory; the run callbacks last. A teardown or reap that fails part way (a container docker
would not remove, a listing it refused) ends the command there with exit `5`
(`500` from the hub): what was removed stays removed, and the socket directory,
the run directory, the config directory and the callbacks stay. Run it again once docker is in order.
A socket directory that cannot be removed, for example because it holds another
user's files, ends the command in the same way, with the run and config
directories and the callbacks kept: the message names what is in the way, so
remove that by hand and run it again.

What this changes for a user who sets nothing:

- After a state directory was moved to another path, containers from before
  0.44.0 no longer pass; the message says how to remove one by hand
  (`docker rm -f <id>`). A run with a recorded container id still passes.
- `stop` with an id the registry does not hold and no container exits `3`
  ("run not found") and no longer reaps by label.
- `stop` and `resume` no longer go on when docker cannot answer the
  inspection, nor `stop` when docker cannot list the run's containers.
- `rm` and the hub's delete keep the run when a container of it cannot be
  removed, a sibling included.
- A container that already carried a label named `<prefix>.reap` with the value
  `no` is no longer reaped by `stop`, `rm`, the hub's delete or the engine at the
  end of a run.
- `rm` and `doctor` name the containers that are kept for that label.
- A run of this version whose `namespace.json` was lost is refused as above
  unless its own container, under the literal name `ralphd-<run-id>`, still exists.

Two installations that do not differ in both the state directory and the
prefix are not supported. With one prefix and two state directories, the check
keeps each command off the other's job container, but nothing tells whose a
sibling is, and a reap for the same run id can take the other's siblings. With
one state directory and two prefixes, they are one installation that changed
its setting: each run keeps its recorded prefix, and either can stop, resume or
remove any run.

## Commands

### `ralphctl start`

Create and launch a job container. Prints the run ID (and with `--json`: run ID,
container ID, API URL, token presence). Before that, it prints exactly one
`rubric: ...` line (task 005, PRD requirement A.3) naming which materiality
rubric this PRD resolves to -- `rubric: inline`, `rubric: by reference
(<path>)` or `rubric: engine default` (`findings.resolve_materiality_rubric`,
the same resolver review uses at review time, [architecture.md](architecture.md));
a referenced rubric path this checkout cannot resolve is warned on stderr
instead of silently falling back.

```
ralphctl start --prd <file|-> [options]
```

| Option | Default | Meaning |
|--------|---------|---------|
| `--prd <file\|->` | required* | PRD markdown (`-` = stdin); *not required if `--template` supplies a `prd.md` skeleton |
| `--template <name>` | none | load job defaults + optional `prd.md`/skills/creds from `<registry>/templates/<name>/` (see below); any explicit flag on this command overrides the template's value |
| `--workspace <dir>[:name]` | none | bind-mount an existing checkout at `/workspace` (a bare `<dir>` with no `:name`); without any `--workspace` the agent clones PRD-listed repos into the run dir. Repeatable for multi-repo jobs (PRD req 27): every entry beyond the first must carry a `:name`, mounted at `/workspace/<name>` instead (e.g. `--workspace ~/src/api:api --workspace ~/src/web:web`); prompts list every mounted workspace name/path so the agent doesn't have to guess |
| `--run-id <id>` | generated | explicit run ID |
| `--iterations <n>` | 25 | shared iteration budget |
| `--max-approaches <n>` | 1 | approach limit; no approach is archived unasked, and `answer --replan` grants one when none is left |
| `--vigilant` | off | per-task verification |
| `--reflect` | off | run one extra `reflect` iteration after the job reaches a terminal state, writing a report + suggested prompt/skill diff to `artifacts/reflection/` (never touches the workspace or run state). That one attempt gets its own timeout floor (`REFLECT_TAIL_TIMEOUT_S`, 600s, still capped by `--iteration-timeout`) instead of the plain 60s floor every other phase gets once `--timeout` has already elapsed -- requirement C (#72): reflect is the run's own post-mortem and a deadline that has already ended the job must not starve the one attempt left to write it down. See [SPEC.md](../SPEC.md) §4.5 |
| `--peer-plan-review` | off | opt-in peer plan-review gate (task 018, PRD requirement K, #101): a peer model approves or objects to the plan before `worker` starts, bounded by `peer_plan_review_max_revisions` revision round trips. Written to the run's `job.yaml` as `peer_plan_review` and visible in `GET /config` (`flags.peerPlanReview`); no `resume` equivalent -- like `--vigilant`/`--reflect`, it is a `start`-time choice only, replayed unchanged by `job.yaml` on every later `resume` |
| `--peer-verdict-gate` | off | opt-in, genuinely blind peer verdict gate (task 020, PRD requirement L, #101): a second, independent peer model re-verifies completed work before terminal success. Written to the run's `job.yaml` as `peer_verdict_gate` and visible in `GET /config` (`flags.peerVerdictGate`); no `resume` equivalent, for the same reason `--peer-plan-review` has none |
| `--mid-plan-review` | off | opt-in mid-plan review episode (task 022, PRD requirement K.2, #169): once per approach, once a declared fraction (`loop.MID_PLAN_REVIEW_FRACTION`) of the plan has already reached terminal-success, run one review iteration scoped to those requirements, opening a cure task per blocking finding through the existing cure machinery (`state.insert_cure_tasks`, the same path an ordinary review's own cure pass takes). Written to the run's `job.yaml` as `mid_plan_review` and visible in `GET /config` (`flags.midPlanReview`); no `resume` equivalent, for the same reason the two peer gates above have none. On a phased plan (one that declares `phases`) it has no effect: the phase review judges the same work, so the episode never runs and the engine emits `mid_plan_review.suppressed_phased` once per phased approach (with the flag on or off), once across a restart |
| `--confirm-last-cure-pass` | off | ask the operator before the last cure round (v0.43 requirement A.8; job.yaml `confirm_last_cure_pass`, visible in `GET /config` as `flags.confirmLastCurePass`; no `resume` equivalent). With it on, a rejection from review or the peer verdict gate, at phase or final scope, that the rejection ladder would cure parks the run in `awaiting_input` instead when exactly one round is left of the approach's cure allowance (review's and the gate's passes share it): `inputQuestion.trigger` is `last_cure_pass`, and the question names the blocking findings and says this is the last round. The ladder's other steps keep their priority (a waiver, a reviewer escalation, an incurable finding, a spent allowance and a spent budget never reach it), and a mid-plan review is never intercepted. Answers: `ralphctl answer <run>` with no `--cure-rounds` (and no `--approaches`) starts that last round from the existing allowance and grants none; `--cure-rounds K` keeps its ordinary meaning (add K rounds, cure); `--cure-rounds 0` and `--approaches +N` replan as at any park; waiving every finding is a pass; the hub's cure action sends no number of rounds on this trigger. The allowance is checked again at the answer: a budget change while parked that left no round replaces the question with the ordinary spent-rounds park |
| `--pre-review-gate CMD` | unset | run the project's own strict gate (lint, complexity, coverage) before the confirmation review (v0.43 requirement A.3; job.yaml `pre_review_gate_cmd`, visible in `GET /config` as `flags.preReviewGateCmd`; no `resume` equivalent). The engine runs `CMD` with `/bin/sh -c` in the workspace, as the agent user with the agent's scrubbed environment, once a granted cure pass of the final review, a phase review or the peer verdict gate has settled: its cure tasks and their replacements are `validated` (vigilant) or `completed` (otherwise); a reopened sweep and a retake are not waited for, and a mid-plan review or a petition remedy never runs it. It runs at the top of the worker pass. Until it ends, what the pass reopened (a sweep, a retake), every sweep task, a phase review that would be dispatched first and the confirmation review wait for it. A cure that a replacement supersedes, or one that was skipped, is no longer waited for; through a chain of replacements only the newest link is waited for, and a split cure's children are waited for in its place. A cure left `failed` with nothing to replace it never settles: no gate is run past it and neither the confirmation review, a phase review nor the held work is dispatched; the pass parks like an unreachable plan, naming the cure, until the plan is repaired (an accepted replacement validated in vigilant mode, completed otherwise); held work blocked behind the failed cure keeps it parked, and an answer that leaves the plan as it was parks it again rather than replanning. The same holds for a replacement that still reads `pending` but depends, directly or through other tasks, on a different cure left `failed` (or `skipped`) with nothing to replace it: it cannot move, so the park names that cure, and once a repair makes it reachable the gate runs once, after every surviving cure and replacement has settled and before the reopened sweep and the confirmation. A task deferred behind other tasks (`untilTasks`) that also carries a time bound or an `until` command is not blocked by a dead task it waits behind: the pass waits for that release instead of parking, and the gate runs once the released task settles; a deferral that waits on the dead task alone parks the pass naming it. Its timeout is the iteration cap or the job's remaining time, whichever is less; its output is scrubbed by the engine's secret redaction. The run emits `pre_review_gate.passed` or `pre_review_gate.failed` (exit status, `timedOut`, and on a failure the last 4,000 characters of output); the first failure of a pass inserts ONE repair task (not a review cure: no cure pass is charged and the pass's lineage and counters stand) whose description carries the exit status and the last 4,000 characters of output and asks the worker to make the gate pass. Once the worker completes it the engine reruns the gate instead of verify, in either mode: exit 0 validates the task, anything else completes it with the failure in its notes and no validation retry. A failed rerun inserts and parks nothing and releases the hold; the confirmation review's prompt then carries the exit status and the last 4,000 characters of output under `## Pre-review gate failed`. An abort ends the gate like an iteration, and a resume that finds it still running (or inside the rerun) runs it again; a rerun that had already ended has its recorded result applied instead, and a repair task recorded but not yet inserted is inserted, so a stopped engine never runs a third gate or releases the hold ahead of the repair. It is no iteration, and the gate and its repair add no cure-pass charge: the granted pass counts as its cure round as before. Unset, nothing changes |
| `--input-timeout MINUTES` | template `input_timeout`, else the registry's `input_timeout_min`, else `60` | the delay of a parked run's first reminder in minutes (see `ralphctl answer` below); nothing else happens when it passes. `0` = one reminder every 24 hours; a negative value exits `2`. Written to the run's `job.yaml` as `input_timeout_min` (always explicit); `ralphctl budget <run> --input-timeout N|+N` changes it live |
| `--dead-end <value>` | none | accepted, without effect and not in `--help` since v0.46; see [Settings of things that are gone](#settings-of-things-that-are-gone) |
| `--no-operator-input-needed-pause` | none | the same: accepted, without effect and not in `--help`; every run parks and waits for its answer |
| `--model <id>` | profile default | model used by any hat with no per-hat override; falls back to the `--template`'s value, then the registry's `model` (`ralphctl config`), then the `--llm` profile's own `model:`. `router` (task 018, requirement E; rung order corrected task 003, #278 B.6) resolves `router_model` first, then the dedicated per-hat table entry (`model_overrides["router"]`/`models.router`), then the worker hat's own `trivial` tier (`model_tiers["worker"]["trivial"]`) when configured, then `model`; see `routerModel`/`routerTimeoutS` under `GET /config` (`docs/api.md`). `--fast-model` and `--model-strategy` (and `ralphctl config set model_strategy`/`fast_model`) are retired (task 006): the parser still recognises the flag names (hidden from `--help`) only so `start` can refuse them with exit `2` naming this `models:`/`model_overrides:` replacement, never a silent no-op; a job.yaml still carrying either legacy key from before task 006 is translated into an equivalent per-hat table at engine load time, never ignored |
| `--no-route-tasks` | on (this is the disable flag) | task 003's router-assisted task-selection opt-out (#278 B.5): by default, once `engine.scheduler.pending_candidates` finds 2+ runnable tasks, the router picks which one to work next (`LoopSupervisor._route_task_selection`); this flag (or a `job.yaml` `route_task_selection: false` key) restores the fully deterministic pick, `engine.scheduler.select_next_task`'s own order, unconditionally. Written to the run's `job.yaml` as `route_task_selection` (always an explicit `true`/`false`) and visible in `GET /config`; no `resume` equivalent -- `resume` never rewrites this key, so the value a run started with is replayed unchanged on every later resume |
| `--no-prd-brief` | on (this is the disable flag) | v0.40.2 (SPEC §4.8): by default the `brief` hat summarises the run's PRD once per PRD content (the composite PRD after a replan gets a fresh one) into `<run>/prd-brief.md`, and worker, task-verify and steer prompts carry it under `## The big picture: PRD brief` with an invitation to read the full PRD; this flag (or a `job.yaml` `prd_brief: false` key) turns that off. The brief hat's model is `models: {brief: ...}` / `brief_model`, else the router's; its harness falls back to the router's (the side call passes no thinking setting). Written to the run's `job.yaml` as `prd_brief` (always an explicit `true`/`false`) and visible in `GET /config` as `flags.prdBrief`; no `resume` equivalent, and resuming a run started before v0.40.2 (no key) turns the brief on |
| `--model-for HAT=REF` | — | per-hat model override (task 008, #60 pillar 4 requirement A), repeatable — e.g. `--model-for worker=amazon-bedrock/eu.anthropic.claude-sonnet-5`. Known hats: `planning\|worker\|verify\|review\|reflect\|router` (`MODEL_HATS`; an unrecognised name still resolves via `model_for`'s anti-downgrade rule rather than erroring). Writes/merges into the run's `job.yaml` `models:` table — the mechanism `model_overrides`/`models:` always was ([llm-profiles.md](llm-profiles.md) unaffected, `docs/api.md`'s `GET /config` `model.overrides`) — the ONLY thing this flag adds is a way to *reach* that table from `start` without hand-editing `job.yaml` and `resume`-ing. Unlike every other `start` scalar above, the table is **merged key by key across levels, not replaced whole**: explicit `--model-for` flags (last one wins for a repeated hat) > the `--template`'s own `job.yaml` `models:`/`model_overrides:` key > `<registry>/config.yaml`'s own `models:`/`model_overrides:` key (a nested mapping, edited directly like `pricing:` below — there is no scalar `ralphctl config set` for a table) > (a named LLM profile has no per-hat table of its own yet, so this rung is presently always empty) > absent, i.e. each hat falls through to `model_for`'s other rungs exactly as before. A malformed value (no `=`) exits `2` naming the expected `HAT=REF` shape |
| `--harness-for HAT=NAME` | — | per-hat agent harness, repeatable — e.g. `--harness-for worker=claude-code`. `NAME` is `pi`, `claude-code` or `codex`; `HAT` is one of the `MODEL_HATS`. Merges per hat into the run's `job.yaml` `harnesses:` table, weakest to strongest: the LLM profile's `harness:` < `<registry>/config.yaml`'s `harnesses:` < the `--template`'s `harnesses:` < this flag. `start` writes every hat's resolved harness, and `resume` replays it. An unknown hat or harness name, or a value without `=`, exits `2`; see "Per-hat harness" below |
| `--model-for-tier HAT:TIER=REF` | — | per-(hat, tier) rung override (task 002/004, #68), repeatable — e.g. `--model-for-tier worker:hard=amazon-bedrock/eu.anthropic.claude-opus-5`. `TIER` is one of the three declared tiers, `trivial\|normal\|hard` (`tiers.TIERS`); `HAT` is the same `MODEL_HATS` vocabulary `--model-for` uses. Merges rung by rung — hat AND tier both have to match for one flag to overwrite another — into the run's `job.yaml` `model_tiers:` table, over the `--template`'s and `<registry>/config.yaml`'s own `model_tiers:` key, the identical three-level order `--model-for` merges `models:` across; see "Per-(hat, tier) override table" below. A hat/tier this flag never names falls through to that hat's plain `--model-for`/`models:` answer (`bundle_for`), not to some cheaper tier — there is no second per-hat table this could conflict with. A malformed value (no `:` before the `=`, or no `=` at all) exits `2` naming the expected `HAT:TIER=REF` shape |
| `--spend-cap HAT=USD` | — | overall spend cap in USD for a hat or `total`, repeatable — e.g. `--spend-cap review=20`. `HAT` is one of the `MODEL_HATS`, `total` or a provider name such as `aigw-openai`. Merges per hat into the run's `job.yaml` `spend_caps.overall`, weakest to strongest: `<registry>/config.yaml`'s `spend_caps:` < the `--template`'s `spend_caps:` < this flag, so it replaces only its own hat's entry. An unknown name (the message lists the valid ones), a provider no model of the lineup is on (the message lists the providers in use; the registry and a template accept one, inert), a zero or negative amount, a value without `=`, or a cap on a hat or provider with no price in the pricing chain exits `2` and creates no run directory; see "Spend caps" below |
| `--spend-cap-approach HAT=USD` | — | the same for the cap on one approach, repeatable — e.g. `--spend-cap-approach worker=5`; merges into `spend_caps.per_approach` the same way |
| `--thinking <level>` | — | pi thinking level; falls back to the `--template`'s value, then the registry's `thinking` (`ralphctl config`) |
| `--price-strategy none\|aws` | none | derive a cost for routes the provider does not price (or prices with an implausible `$0`): `aws` uses ralphd's built-in AWS Bedrock rate table, `none` leaves such a cost `unavailable`. Written to the run's `job.yaml` as `price_strategy` (so `resume` replays it) and visible in `GET /config` (`priceStrategy`); falls back to the `--template`'s value, then the registry's `price_strategy` (`ralphctl config`), then the `--llm` profile's own `price_strategy:` — see "Built-in AWS Bedrock rate table" below |
| `--notifier-url <url>` | unset | endpoint the engine's notify hat tool POSTs operator updates to (task 010, PRD requirement B.2, #197) -- configuring the channel no longer requires `start` -> `docker stop` -> hand-edit `job.yaml` -> `resume`. Written to the run's `job.yaml` as `notifier_url` (so `resume` replays it) exactly like `--price-strategy` above; when the flag is absent it falls back to the `--template`'s own `notifier_url:` key (`notifier_url` is one of the template scalar fields, see "Templates" below), and a `notifier_url:` key hand-added to a started run's own `job.yaml` reaches the config the same way. It has no registry-wide level of its own (`ralphctl config`), unlike `--price-strategy`: an endpoint is one operator's channel for one job, not a fleet-wide default. Precedence: `RALPHD_NOTIFIER_URL`, read by the engine inside the container at load time, overrides everything below unconditionally (a single-run override with no job.yaml edit); then the flag, then the template's key; unset means unconfigured, and the notify hat tool answers "no notifier URL configured" instead of raising |
| `--review-clone-protocol <command>` | unset | the command line -- a workspace-relative script, plus any arguments it needs -- the `review` and `verdict_gate` hats run inside their disposable clone to prove that clone is what they are measuring, in place of the Python `pip install -e .` plus `__file__` assertion those prompts otherwise spell out (#208). A product with no `pyproject.toml` cannot satisfy that recipe, so a hat honouring its prompt measures nothing and rejects `curable: false` on every approach; naming the product's own equivalent here authorizes it at launch, where it is auditable, instead of through a mid-run `ralphctl amend --wave`. **The value is the command the hat runs, as written** (#265): the whole string is rendered **verbatim** into the `## Disposable-clone protocol (operator-authorized)` block -- the engine introduces no shell, performs no argv parsing on it and invents no quoting convention, so a script that itself requires an argument can be named through this same flag exactly as it is invoked anywhere else. Worked example: a Go product's `ci/review.sh` requires at least one argument and exits 2 with none, so `--review-clone-protocol 'ci/review.sh smoke'` names it complete with the argument it needs, and the hat sees `` `ci/review.sh smoke` `` in its prompt unchanged. A bare path with no arguments (the only shape used before #265) renders exactly as it always has. Written to the run's `job.yaml` as `review_clone_protocol` (so `resume` replays it) exactly like `--notifier-url` above, and when the flag is absent it falls back to the `--template`'s own `review_clone_protocol:` key (one of the template scalar fields, see "Templates" below); a key hand-added to a started run's own `job.yaml` reaches the config the same way. No registry-wide level (`ralphctl config`): the command is a property of one product's repository, not a fleet-wide default. The engine neither runs nor validates it -- it renders it into every hat's prompt as above, and the judging hat requires exit 0 before citing any measurement from that clone. Unset leaves the prompts' Python recipe as the protocol, so an existing run is unaffected |
| `--llm <profile>` | `host` | LLM profile ([llm-profiles.md](llm-profiles.md)); falls back to the registry's `default_llm_profile` (`ralphctl config`) if set
| `--billing-payer TEXT` | the `--llm` profile's `billing.payer` | who pays for this run's tokens, a free-text label (#298) written into the run's `job.yaml` `billing` block and shown by `ralphctl cost`/`status` and the hub's by-payer table. Falls back to the profile's `billing:` block (for `--llm host`, the registry `config.yaml`'s `billing:` mapping, see "Who pays" below), then to the profile name (`host models.json` for host). A blank value, or one holding a control character such as a newline, exits `2`; so does either billing flag with `--llm none` |
| `--billing-basis metered\|subscription\|chargeback\|free` | the profile's `billing.basis`, else `metered` | how those tokens are billed (#298): `metered`/`chargeback` report the priced cost, `subscription`/`free` report `$0` with the list price apart as the list-equivalent. The `claude-code` harness bills `subscription`, so a different basis on a `claude-code` profile exits `2` -- unless the job's model is a key of the profile's `anthropic_compatible` `models`, which bills that block's basis (any other `--billing-basis` exits `2`); a `codex` profile bills `metered` and `subscription` on it exits `2` too |
| `--llm-env KEY=VAL` | — | ad-hoc env additions to the LLM config (repeatable) |
| `--llm-header NAME:VALUE` | none | set this HTTP header on every provider of the resolved pi config (`NAME=VALUE` also accepted; repeatable; a same-named header the profile already carries -- whether set per-provider or via the profile's own top-level `headers:` shorthand (#177) -- is overridden, others are kept; `${env:}`/`${file:}`/`${cmd:}` resolve on the host); falls back to a `--template`'s own `llm_header:` list (task 045, #177) — see [llm-profiles.md](llm-profiles.md) for the full flag > template > per-provider profile headers > top-level profile `headers:` precedence, and the `ralphctl resume` section below for `resume --llm-header`'s override |
| `--forward-env NAME\|PREFIX_*` | — | forward host env var(s) into the container, by exact name or prefix glob (repeatable). Required for any non-standard vars — see [llm-profiles.md](llm-profiles.md) |
| `--skills <dir>` | — | mount a skills directory (repeatable) |
| `--creds <dir>` | — | mount a credentials directory (see below) |
| `--allow-docker` | off | mount the host docker socket into the job container — **root-equivalent host access**, see below. Recorded (on or off) for the run, so every later resume and auto-resume re-applies it (#297) |
| `--docker-reap caller\|all\|all-but-kept` | registry's `docker_reap`, else `caller` | the run's [`docker_reap`](#docker-reap) setting, recorded with the run and kept by later resumes |
| `--image <ref>` | built from source (`ralphd:<hash>`) | pin an exact engine image instead of building one — see "The job image" below; falls back to the registry's `image` (`ralphctl config`) if set |
| `--base-image <ref>` | — | build the job image **on top of** this one — see "Bring your own base image" below. Mutually exclusive with `--image` |
| `--dockerfile <path>` | — | build **this** Dockerfile (with its own directory as the build context) into that base image instead of naming one that already exists — see "Bring your own base image" below. Mutually exclusive with `--image` and `--base-image` |
| `--on-complete idle\|exit` | exit | post-completion behavior; `idle` is an explicit debugging opt-in; falls back to the registry's `on_complete` (`ralphctl config`) if set |
| `--on-complete-cmd <cmd>` | — | shell command run once by the engine (in-container) on reaching a terminal state; receives `RALPHD_RUN_ID`/`RALPHD_STATE`/`RALPHD_VERDICT` env vars; failures are logged (`events.jsonl`, `level: error`) but never affect the job's verdict or the engine's exit code |
| `--timeout <dur>` | 8h | job wall-clock limit (`45m`, `8h`, `2d`) for `planning`/`worker`/`review`/`verify` -- the post-terminal `reflect` iteration (`--reflect`) is exempt from being squeezed down once this limit is already behind the run; see the `--reflect` row |
| `--iteration-timeout <dur>` | 45m | per-iteration limit |
| `--infra-outage-budget <seconds>` | 14400 (4h) | wall-clock budget for riding out one LLM-endpoint outage: infra-classified faults (connection errors, 429/529, overloaded, throttling — see [architecture.md](architecture.md)) keep being retried while one episode's accumulated backoff wait stays under this budget. Waiting costs no iterations and no approaches. Written to the run's `job.yaml` as `infra_outage_budget_s` and visible in `GET /config` (`budgets.infraOutageBudgetS`) |
| `--auto-resume` / `--no-auto-resume` | on | opt this run in to (or explicitly out of) self-recovery: `ralphctl doctor --fix` resumes a run recorded non-terminal whose container has vanished or exited (the dangling-container condition `doctor`/`repair`/`status` report). Host-side setting — recorded with the run's other start-time wiring in `<registry>/configs/<run-id>/auto-resume.json`, never passed into the container, so it survives every later `resume` (the container is replaced, the config dir is not). Falls back to the registry's `auto_resume` (`ralphctl config`) if set; `--no-auto-resume` overrides a template/registry opt-in. The default is **on** since v0.7 — a dangling unattended run is worth more resumed than left until someone notices, and the crash-loop guard bounds the cost of a run that cannot start (see `doctor --fix` below). To keep a run out of the sweep, start it with `--no-auto-resume`; to opt the whole registry out, `ralphctl config set auto_resume false`. The default lives in exactly one place in the source (`AUTO_RESUME_DEFAULT` in `src/ralphd/cli/main.py`) |
| `--port <n>` | auto | host port for the API. When ralphctl picks the port and docker reports it already allocated (another container took it between the probe and the publish), `start`/`resume` retry on a fresh port, up to five tries; an explicit `--port` is never replaced. |
| `--api-bind <addr>` | 127.0.0.1 | host interface to publish on |
| `--network <net>` | docker default (bridge) | docker network for the job container. `host` shares the host network namespace so the job can reach host-only / VPN / tailnet services; with `host` there is no port publishing — the engine itself listens on `--port` bound to `--api-bind` (via `RALPHD_PORT`/`RALPHD_BIND`). Any other value is passed to `docker run --network` with normal `-p` publishing. Recorded in `host.json` and the [launch record](#the-launch-record); `resume` reuses the latter's. Falls back to the registry's `network` (`ralphctl config`) if set. |
| `--api-token <t\|auto>` | none | require bearer auth on **every** route (`auto` generates + stores); a **network control** (who on the network the operator exposed the port to may call the API at all) — it was **never a container boundary** and is orthogonal to the mutating-only control token `start` always provisions regardless of this flag (task 005/#62, requirement A — see `docs/api.md`'s "container boundary" section for the code-derived detail) |
| `--env KEY=VAL` | — | extra container env (repeatable) |
| `--no-detach` | detached | stream events until completion instead of returning at launch; the exit code says the supervisor finished: `0` for any final verdict (`verified`, `unverified`, `unreviewed`), the verdict itself being in the streamed events and the run's status (`ralphctl status`). The verdict is read from the engine API and, whenever the API stops answering at container exit (refused, reset, an error status, truncated or unparseable reply), from the run's persisted `status.json`, so a final verdict exits `0` whatever the API does at exit. A source the CLI cannot read reports no verdict rather than failing: a `status.json` that is missing, not UTF-8, not JSON or not a file, and an event stream that breaks mid-line, all fall under the same rule. When neither the API nor a readable `status.json` reports a verdict there is nothing to read (a run held `exhausted` has none yet; a run whose API and status are both gone or unreadable has none to read): the command exits `1` and names the run directory, never with a traceback. `resume --no-detach` follows the same rule. A launch that could not write the [endpoint record](#the-endpoint-record) is not followed: the command exits `1` and leaves the run running. An engine API that binds slowly (a loaded host) does not end the stream early: while the job container is still running the follower keeps retrying the connection, and it falls back to the run's status only once the container is gone |
| `--on-event <cmd>` | none | register `CMD` as a [run callback](#run-callbacks-what-wakes-one-and-what-it-receives) of the new run; repeatable. The registration is stored before `docker run` and starts at the beginning of the record, so no event is missed, even when the run ends before `start` returns. With `--json`, `start` then also prints `"callbacks": ["cb-…"]`, one id per distinct command. The command is visible in the argument list of this `ralphctl` process and in the shell's history, so keep a secret in a file that the command reads; a usage error of `start` does not repeat its arguments when one of them begins with `--on-event` or an accepted abbreviation of it (see [the limit of this](#ralphctl-on-event-run-id---exec-cmd----remove-id)). An empty command or one longer than 8 KiB exits `2` before anything is created; a registration that cannot be stored exits `1` before `docker run`, after removing what `start` had created; a start that fails later, up to its container being up, removes the registration with the run's directories, its control directory included, and the container it made; a callback process that cannot be started changes no exit code and stderr says why. See [`ralphctl on-event`](#ralphctl-on-event-run-id---exec-cmd----remove-id) |

Credentials (`--creds <dir>`) — **env-file convention**: prepare every credential
set the job needs as a `<name>.env` file (`KEY=value` lines) in one directory:

```
creds/
├── github.env        # GITHUB_TOKEN=ghp_…
├── jenkins.env       # JENKINS_URL=… JENKINS_USER=… JENKINS_TOKEN=…
└── sonarqube.env     # SONAR_TOKEN=…
```

These land at `~/.creds/*.env` (mode 0600) inside the container, and the phase
prompts tell the agent which files exist and to source the one it needs
(`set -a; . ~/.creds/github.env; set +a`) — values are never auto-exported into
every process. Recognized extras (`gitconfig`, `git-credentials`, `netrc`,
`ssh/`) are placed conventionally; an executable `setup.sh` runs once before the
first iteration. Nothing from this directory is copied into the run dir or logged.

**Non-secret values: `<name>.vars`.** Every value in a `*.env` file is treated as
a secret and masked in transcripts, notes and review evidence, so a server URL or
a user name kept there becomes unreadable. Put such values in a companion
`<name>.vars` file (`KEY=value` lines) beside the `.env` and have the `.env`
source `~/.creds/<name>.vars`. A `*.vars` file is copied by `--creds` (and from a
template's `creds/`), placed by the engine at `~/.creds/<name>.vars` (mode 0600)
and rebuilt on every placement, so deleting one takes effect — exactly like a
`.env` — with one difference: **its values are never scrubbed**. The name-based
masking still applies to the variable *names* (`*TOKEN*`, `*KEY*`, `*SECRET*`,
`*PASSWORD*`), so a token pasted into a `.vars` file by mistake is still
treated as secret by name, but it is not a place to keep one.

Exactly these are copied from the directory: `*.env`, `*.vars`, `gitconfig`,
`git-credentials`, `netrc`, `setup.sh` (files) and `ssh/` (a directory). **Nothing
else is dropped silently**: `start` names every other file and directory on
stderr, one line each, e.g. ``--creds: ignored `foo.txt` (not `*.env`, `*.vars`
or a recognized extra)`` (a directory reads ``ignored directory `extras/` ...``).
`ralphctl doctor` reports the same for the registry's default creds directory
(`<registry>/creds`) and for every template's creds directory (the `creds:` name
in its `job.yaml`, default `creds/`): a `! creds files `--creds` would not copy`
block in the human report and a `credsSkipped` list (`source`, `path`, `name`,
`directory`) in `--json`. Report-only: it never changes `ok`.

The job image (`--image <ref>`) — by default `start` **builds it**, keyed by the
content of its inputs: `container/` (the Dockerfile and its entrypoint),
`pyproject.toml` and `src/ralphd/`. Those hash to a short digest, the image is
tagged `ralphd:<hash>`, and the build runs only when that tag is missing from
the local daemon. So:

- a source change produces a new tag automatically — running a stale engine is
  structurally impossible rather than something you have to remember;
- a repeat `start` on unchanged sources is a single image lookup and no build;
- files that cannot change what the engine does inside the container (`tests/`,
  `docs/`, and `artifacts/`, which a *running job* writes) are outside the hash,
  so they never invalidate a cached image.

Build output streams to stderr, prefixed and bounded — the first 200 lines,
then a notice; if the build fails, the last 40 lines are printed as context and
`start` exits `1` **before creating the run dir or config dir**, so a broken
build never leaves a half-registered run behind (re-run the same `--run-id`
once it is fixed). The build defaults to the legacy builder
(`DOCKER_BUILDKIT=0`) because a build from inside a job container has the
static docker client only; set `DOCKER_BUILDKIT=1` yourself to override that.

An explicit reference — `--image <ref>`, the `RALPHD_IMAGE` environment
variable, a `--template`'s `image:`, or the registry's `image`
(`ralphctl config set image ...`) — **pins exactly that image**: nothing is
hashed and nothing is built, which is how you deliberately run an older
engine.

A `pipx`/wheel install has no checkout next to it, so the wheel **ships the
image inputs as package data** (`ralphd/_image/`: `container/`,
`pyproject.toml` and the two metadata files `pip install` reads). `start` then
stages those, plus the installed engine itself, into a build context laid out
exactly like a checkout — which hashes to the same `ralphd:<hash>` a checkout
of that version builds, so the two share the image cache. It is never silent:
each such build prints

```
ralphctl: job image inputs come from this install's own package data (…/ralphd/_image): …
```

and `doctor` reports it as `imageStaleness.inputs` (`checkout` / `packaged` /
`none`). Only an install with *neither* a checkout nor package data can hash
nothing: that says so on stderr too and falls back to `ralphd:dev`. See
[architecture.md](architecture.md) for why the shipped-inputs option was chosen
over pinning a published tag.

Bring your own base image (`--base-image <ref>`) — when your repo needs a
toolchain the default image does not carry (a JDK, a Go toolchain, a specific
node), hand ralphd that image as a **base**, not as the job image: it is not
run directly (it has no `ralphd-engine` in it). `start` generates a Dockerfile
that layers the engine and pi onto it — pi at the version `container/Dockerfile`
pins, the engine installed from the source tree into its own venv, so your
image's own python installation is left alone — builds it with the ralphd source
root as the build context, and runs the result:

- the derived image is tagged `ralphd-derived:<hash>`, where the hash covers the
  base reference, the same image inputs as above **and** the generated recipe,
  so a new base, a new engine or a new ralphd each produce a new tag;
- it is cached exactly like the default image: one lookup, a build only on a
  miss, so a second `start` from the same base builds nothing;
- your base only has to carry your toolchain. The recipe installs what the
  engine shells out to (`git`, `curl`, `jq`, `rg`, `ps`, `python3`) and a
  new-enough node **only if the base lacks them**, via the base's own
  `apt-get`; a base with neither the tools nor `apt-get` fails the build with a
  message naming what is missing rather than producing a broken job image;
- a failed derived build aborts `start` the same way (exit `1`, no run state).

Build the base yourself (`--dockerfile <path>`) — when the toolchain your repo
needs is a *recipe* rather than an image somebody already pushed, hand ralphd
the Dockerfile instead of the image. It is built **with the Dockerfile's own
directory as the build context** (so a `COPY settings.xml` line in it means what
its author meant), tagged `ralphd-base:<hash>` over that whole context, and then
used exactly as a `--base-image` would be: the engine and pi are layered on top
and the derived image is what runs. Two builds, two cache keys, one rule — hash
the inputs, look the tag up, build only on a miss:

- any change inside the context (the Dockerfile itself, or a file it copies in)
  is a new `ralphd-base:<hash>` **and** a new `ralphd-derived:<hash>`; an
  unchanged context and an unchanged engine is two tag lookups and no build;
- the Dockerfile's own name is part of the hash, so a context carrying both
  `Dockerfile` and `Dockerfile.ci` yields two base images, not one;
- a path that does not exist, a directory, or a file with no `FROM` instruction
  is refused up front (exit `2`) naming the file — not thirty seconds into a
  build. Commit the recipe next to your repo (`ci/Dockerfile`) and the job image
  is reproducible without you;
- the run's `job.yaml` records `dockerfile:` (or `base_image:`). `ralphctl
  resume` rebuilds only a `base_image:` recipe, and only when the image the run
  actually ran is gone; it never rebuilds a `dockerfile:` one, so then you
  build the image yourself and give it with `--image` (see "Resuming on the
  same image" below).

**Which image ran, and how it is recorded.** `start` writes the resolution into
the run dir's `host.json` (and `GET /status` / `ralphctl status --json` report
the same fields, see docs/api.md):

| field | meaning |
|-------|---------|
| `image` | the reference the container was started with |
| `imageId` | the daemon's content id for the image the container **actually got**, read from the container itself — so a pinned tag docker pulled, or a tag that moves later, is still identified |
| `imageSource` | `pinned`, `cached`, `built`, `unhashable`, `recorded` (a resume reproducing the record) or `default` (a pre-v0.6 run dir with neither a record nor a recipe) |
| `imageHash` | the content hash the tag was built from; absent for a pin, where staleness is unknowable |
| `imageBase` / `imageDockerfile` | the base and the operator recipe behind a derived image |

`ralphctl status` prints the first two as one line —
`image:     ralphd:9f2c1a4b7d80  (id 0f1e2d3c4b5a)` — and omits the line
entirely for a run dir that records no image. Task 032 (F.6) grows that same
line with the running engine's own version, whenever `status.json` carries
one (task 030's `engineVersion`) — `image:     ralphd:9f2c1a4b7d80  (engine
0.20.2, id 0f1e2d3c4b5a)` — right beside the content-hash tag, never as a
separate line, and never changing the tag's own spelling.

**Resuming on the same image.** `ralphctl resume` must not swap the engine
mid-run, so it prefers the recorded image over re-resolving anything, ranked:

1. `--image <ref>` pins, as everywhere else;
2. **the image this run started on**, from its
   [launch record](#the-launch-record) — by reference
   while the reference still names the recorded id, by the recorded **id** once
   a mutable tag (`ralphd:dev`) has moved. Nothing is hashed and nothing is
   built on this path, so a resume after you edited the sources (or the
   Dockerfile) continues on the same image it always ran;
3. a `base_image:` recipe from `job.yaml`, rebuilt, once the recorded image is
   genuinely gone from the daemon, or when a run without an intact record is
   resumed with `--default-image`;
4. `ralphd:dev`, for a run without an intact record and without a recipe,
   resumed with `--default-image`.

**A `dockerfile:` recipe is never rebuilt by `resume`**: its Dockerfile and build
context may lie where the job, or an earlier job, could write. When the recorded
image is gone and the recipe is a `dockerfile:` one, or there is none, `resume`
(and `doctor --fix`'s automatic resume) exits `2` and changes nothing. The
message names the image; build it yourself, then run `ralphctl resume <run-id>
--image REF`, which keeps the recorded workspaces. `--default-image` on a run
with a `dockerfile:` recipe is refused the same way. Every other step down from
2 is a warning on stderr naming what could not be reproduced.

**Which image runs, and who gets to say.** `image`, `base_image` and
`dockerfile` are three answers to one question, so they are settled as a unit:
the most specific **level** that answers at all wins whole, and the other two
keys are not filled in from further down.

| level | how you set it |
|-------|----------------|
| command line | `--image` / `--base-image` / `--dockerfile` |
| the `--template`'s `job.yaml` | `image:` / `base_image:` / `dockerfile:` |
| the registry's `config.yaml` | `ralphctl config set image` / `config set base_image` / `config set dockerfile` |
| nothing set anywhere | build `ralphd:<hash>` from the source tree |

So `--dockerfile ci/Dockerfile` on the command line **replaces** a standing
`ralphctl config set image ...` pin instead of colliding with it. Setting two of
the three *within one level* is a usage error (exit `2`): there is nothing to
rank them by, so ralphd refuses rather than picking one and being silently
wrong. `RALPHD_IMAGE` is deliberately not a level of its own — it is ambient, so
it pins when nothing else answers and is refused by name when something does.

`--base-image`/`--dockerfile` and `--image` are different things — one supplies
an ingredient, the other pins a finished image — so passing both (including
with `RALPHD_IMAGE` set) is a usage error (exit `2`), as is a base reference
that is not a plain image reference.

Skills (`--skills <dir>`, repeatable): one directory per skill (must contain
`SKILL.md`). If the given dir has no `SKILL.md` but every immediate child does,
it expands to the children — so both `--skills ./skills/git` and
`--skills ./skills` (a folder of skills) work; anything else is a usage error.
Skills are copied at start (later host edits don't affect the running job) and
scoped per job — there is deliberately no "forward all host skills" mode.

#### Settings of things that are gone

v0.46 removed the `dead_end` setting, the resolver hat and the absorption cap,
and every run parks. Settings, templates and command lines of an older version
that name them are still accepted and have no effect:

- the keys `dead_end`, `dead_end_resolutions`, `dead_end_resolutions_per_task`,
  `task_absorption_max_iterations` and `operator_input_needed_pause: false` in
  `<registry>/config.yaml`, a template's `job.yaml` or a run's `job.yaml`;
- the flags `--dead-end <value>` (`start`, `resume`) and
  `--no-operator-input-needed-pause` (`start`);
- the variable `RALPHD_TASK_ABSORPTION_MAX_ITERATIONS`, on the host or passed to
  the job;
- an entry for `resolver` wherever a hat is named: `models`, `model_overrides`,
  `model_tiers`, `harnesses`, `thinking_overrides`, `spend_caps`, their flags,
  and a `prompts/resolver.md` override.

A `start` or `resume` that finds any of them prints one warning that lists the
names, for example `ralphctl: warning: ignored, as ralphd no longer has what
they name: dead_end, resolver`. A run that 0.45 started names some of them in
its own `job.yaml`, so its `resume` prints the warning too.

Job templates (`--template <name>`, PRD req 25): a directory
`<registry>/templates/<name>/` (e.g. `~/.ralphd/templates/<name>/`, or under
`RALPHD_REGISTRY` if set) may contain:

```
templates/<name>/
├── job.yaml     # optional: scalar job defaults (see below)
├── prd.md       # optional: PRD skeleton, used when --prd is omitted
├── creds/       # optional: default --creds directory (same convention: *.env, *.vars, recognized extras)
└── <skill-dir>/ # optional: default skill(s), referenced by job.yaml's `skills:` list
```

`job.yaml` may set any of: `iterations`, `max_approaches`, `vigilant`,
`reflect`, `on_complete`, `on_complete_cmd`, `timeout`, `iteration_timeout`,
`llm`, `model`, `thinking`, `notifier_url` (task 010, requirement B.2 --
the `--notifier-url` endpoint), `skills` (a list of directory names
relative to the template dir), `creds` (a directory name relative to the
template dir, default `creds`: a template's `creds/` directory is copied even
when it has no `job.yaml` or its `job.yaml` names no `creds`), and `prd` (a filename relative to the template dir, default
`prd.md`). Every one of these has a corresponding `start` flag; **an explicit
flag on the command line always overrides the template's value** for that
field (`--skills`/`--creds` override wholesale, not merge). For `image`,
`on_complete`, `network`, and `llm`, fields the template doesn't set fall
back next to any matching `ralphctl config` registry default
(`image`/`on_complete`/`network`/`default_llm_profile`), and only then to
the hardcoded default (for `image`, to building `ralphd:<hash>` from source
— see "The job image" above); every other field falls straight back to its
hardcoded default. `job.yaml` may also set `llm_header` (task 045, #177): a
list of `--llm-header`-shaped `Name: value`/`Name=value` strings. This one
is NOT override-wholesale like the fields above — an explicit `--llm-header`
flag is appended AFTER the template's own list, so a later spec for the same
name wins: flag > template > the profile's own `pi.providers.<p>.headers:` >
the profile's own top-level `headers:` shorthand (#177), with no
registry-wide level. An unknown `--template`
name exits `3` naming the expected path; a malformed `job.yaml` (not a
mapping) exits `2`.

A started run's OWN `job.yaml` (as opposed to a template's) may also carry
`llm_headers` (task 047, #177, plural -- distinct from the template input
key above): the DISPLAY copy of that run's resolved `--llm-header` map,
written once by `start` right beside `model`, with every value that came
from a `${env:}`/`${file:}`/`${cmd:}` reference already replaced by `***`.
It is informational only -- the functional (unmasked) values `resume`
replays live in the run's own `<cdir>/llm-wiring.json`, never in `job.yaml`
itself -- which is why `ralphctl docs <run> job.yaml` (redacted the same
mechanical way as everything else in that file) is where an operator reads
it, not `JobConfig`.

Docker siblings (`--allow-docker`) — default **off**. Gives the job the host docker
socket (default `/var/run/docker.sock`; override with `RALPHD_DOCKER_SOCK`)
and adds the socket's group to the container so the agent can run
`docker build` / `docker run`. **Warning: the docker socket is root-equivalent
access to the host** — the job can mount any host path and start privileged
containers; grant it only to PRDs you trust as much as your own shell. ralphctl
prints this warning to stderr at launch.

A job image with the label `ralphd.docker-proxy=1` (those `ralphctl` builds)
gets the socket behind a proxy that labels what the job creates: `start`, and
`resume` with docker access, mount
it at `/run/ralphd-docker/host.sock`, with the run's socket directory
`<registry>/sockets/<run>/` beside it, and `rm` and the hub's delete remove that
directory. A `start` that finds one left under its id replaces it, and so does a
`resume` that needs one; either ends with exit `1` if it cannot. An image without the label gets the socket at `/var/run/docker.sock`
and a warning that labels are not enforced; it is pulled first if it is not on
the daemon. Such an image is refused with exit `2` under a label prefix other
than `ralphd`, under a `docker_reap` other than `caller`, and while a container
of the same run id that is labelled `<prefix>.reap=no` exists, for example one
that `rm` of an earlier run left. `resume` makes these checks last, after the
socket's, and before it changes anything; a `base_image` derivative that it has
yet to build counts as an image with the proxy and is not pulled. `SPEC.md` §13.2 lists everything that is
passed. The variables in that list, and [`RALPHD_PRINCIPAL`](#principal), are
reserved: `--env`, `--llm-env` and `--forward-env` do not pass them on.

Sibling rules the agent is told (and you should know):

- **Docker access belongs to the run, not to one container (#297).** `start`
  records it — on or off — in `<registry>/configs/<run>/docker-access.json`
  (`{"allow_docker", "setBy", "at"}`, mounted read-only into the container),
  and every later container for the run re-applies it: a bare `resume`, a
  `doctor --fix` auto-resume, the abort → edit `job.yaml` → resume recipe.
  The socket is re-validated and the warning re-printed on each of them.
  `resume --no-allow-docker` drops it and records that, so it stays dropped;
  a run started without the flag never gains it unless a resume passes
  `--allow-docker` explicitly. `ralphctl status` and the hub show it as a
  `docker:` line.

- Containers the job starts are **siblings on the host daemon** — their `-v`
  paths are *host* paths. ralphctl injects `RALPHD_HOST_WORKSPACE`,
  `RALPHD_HOST_RUN_DIR`, and `RALPHD_RUN_ID` so the agent can mount the right
  dirs; container-local paths mount empty and can litter root-owned dirs on
  the host.
- Siblings must carry **both** `--label ralphd.run=<run-id>` and
  `--label ralphd.role=sibling` (the job container always carries the run
  label plus `--label ralphd.role=job` so the two can be told apart; the job
  also gets `RALPHD_SELF_CONTAINER_ID` naming its own container), both with
  the run's [label prefix](#installations-and-the-label-prefix) in place of
  `ralphd` when it has another —
  `ralphctl stop`/`rm` reap everything with the run label,
  best-effort, and (v0.38) the engine itself removes the containers carrying
  both `ralphd.run=<run>` and `ralphd.role=sibling` once the run reaches a
  terminal state (`succeeded`, `failed`, `aborted`, `exhausted`),
  when the job has docker access, emitting `siblings.reaped` with the count and
  any per-container error. Every one of these reaps leaves a container labelled
  `ralphd.reap=no`, and a listing that fails removes nothing. `ralphctl doctor`
  lists stray labeled containers, under the installation's own prefix, whose run
  no longer exists.
- **Never clean up by the run label alone** — and the agent is told so in
  every prompt. From inside
  the job, `docker rm -f $(docker ps -aq --filter
  label=ralphd.run=$RALPHD_RUN_ID)` also matches the job container: the run
  dies mid-iteration, that iteration's work and transcript are lost and the run
  dir is left non-terminal (issue #7). The sanctioned form adds the role
  filter and leaves `reap=no` — `docker ps -a --filter
  label=ralphd.run=$RALPHD_RUN_ID --filter label=ralphd.role=sibling --format
  '{{.ID}} {{.Label "ralphd.reap"}}' | awk '$2 != "no" {print $1}' | xargs -r
  docker rm -f` — and end-of-run reaping is ralphctl's job, not
  the agent's. The prompt writes these labels with the run's prefix, says which
  containers will be reaped under the run's `docker_reap`, and labels an image
  build only under the default prefix. Host-side, `stop`/`rm` filter on the run label alone on purpose
  (they *should* take the job container too).
- Prefer `--rm` for short-lived siblings; detached unlabeled containers,
  built images, and volumes outlive the job (only *containers* are reaped).
- **Toolchain in a sibling** — the intended answer whenever a job needs a
  toolchain the engine image doesn't ship (Go, Rust, a JDK, tmux, a database):
  the job builds a small image from a `ci/Dockerfile` it commits to the target
  repo and runs each command in a `--rm --user 1000:1000` sibling with the
  *host* workspace path bind-mounted. The prompts spell the recipe out; see
  [architecture.md §6](architecture.md#toolchain-in-a-sibling) for the
  verified facts and failure modes, and `examples/skills/toolchain-sibling/`
  for a ready-made skill (`--skills examples/skills/toolchain-sibling`) with a
  copy-pasteable `run.sh` wrapper.

Exit: `0` started · `1` container failed to start · `2` bad options (including
a missing/invalid docker socket with `--allow-docker`).

### `ralphctl runs`

List all runs (live and historical) from the registry, **newest first**.

```
ralphctl runs [--state starting|running|paused|awaiting_input|finishing|exhausted|succeeded|failed|aborted]
              [--sort runId|state|verdict|phase|approach|tasks|iterationsUsed|startedAt|cost]
              [--reverse]
```

`--state` is an **exact match** on the recorded `state` — every state a run
dir can hold, `starting` included — and not a constrained choice set: an
unrecognised value simply matches nothing (exit `0`, empty table), whereas an
unrecognised `--sort` key is a usage error (exit `2`, below).

A run that spent a budget is `exhausted`, and the state column names it:
`exhausted (iterations)`, `exhausted (time)`, `exhausted (approaches)` or, for a
spent spend cap, `exhausted (spend:<hat>)` (also `spend:<provider>`, `spend:total`,
`spend:<hat>:approach` and `spend:<provider>:approach`) (the
`--json` rows carry `exhaustedBudget` beside the rendered `stateDisplay`).
`ralphctl status` prints the same text on its `state:` line, and the hub run
list and run page show it too. `ralphctl resume` leaves the hold only with a
top-up of that budget (for a spent cap, `budget --spend` or `--spend-approach`),
see below.

Columns: run ID, state, verdict, phase, approach, tasks, iterations
used/budget, started (absolute local time via the shared formatter, see
`status` below), cost (the run header's total string, e.g. `$0.5600`,
`$0.2500+ (partial, rest unavailable)` or `unavailable`; blank for a run with
no `usage`; `--json` carries it as `costDisplay` beside the raw `costUSD`).
When something waits for you in a listed run, a last column **waiting** shows how
many items that run's [waiting list](#what-waits-for-you) has and their reasons,
`2 (petition, declared)`, blank for a run where nothing waits (`waiting` and
`waitingReasons` in every `--json` row).
The **approach** column renders the counter against its limit (task 007,
issue #16): `2/3` for a run with `maxApproaches` recorded, a bare `2` for a
pre-v0.6 run dir where the limit is unknown (the live config's limit is never
guessed in), and **blank** for a run that has not entered the review ladder
yet — never `/3`, never the literal `None`. Same renderer as `ralphctl
status` and the hub (`ralphd.engine.state.format_approach`).

The **tasks** column (task 015, issue #21) is the hub run list's TASKS cell
flattened to one string by `ralphd.engine.state.format_task_column`:

```
RUN                      STATE      VERDICT    PHASE     APPROACH TASKS        ITER    STARTED
selfdev-v06              running    None       worker    1/3      5/7 ⚠        41/250  2026-09-02 11:04:07 +0000
nightly-docs             succeeded  verified   review    2/3      7/7          18/60   2026-09-01 22:10:00 +0000
fresh-start              starting   None       None                            0/250   2026-09-02 12:00:00 +0000
```

- `5/7` — completed/total, counted from that run's own `tasks.json` with the
  engine's `state.task_counts`, through the **hardened last-good reader**
  (issue #15) with `persist=False`: a poll that finds the `tasks.json` view
  unparseable shows the last plan that parsed rather than blinking to nothing,
  and the CLI never writes a cache into somebody else's run dir.
- **blank**, never `0/0`, for a run whose agent has not written a plan yet —
  and equally for a `tasks.json` that will not parse with no last-good payload
  behind it (that is ignorance, not a plan of zero tasks).
- `⚠` marks a plan with a **failed** (under either meaning — see below),
  **validation-failed** or **in-progress** task (the same states the hub flags;
  pending work is not trouble). The flag
  *sentences* do not fit a column, so they are not abbreviated into a private
  wording here: `--json` carries them verbatim in `tasksTrouble`
  (`["1 failed (requirement-unmet)", "1 validation-failed", "1 in-progress"]`)
  and `ralphctl status <run>`
  prints the full summary.
- `stale` after the fraction means the number came from the last-good payload
  (`tasksSource: "last-good"`), the same label the hub shows as a pill.
- One **local** read per listed row (after `--state` filters), never a `GET
  /tasks` proxy call — so a run whose container is long gone shows its
  fraction exactly like a live one, and listing N runs costs no round trips.

The row itself is built once, by `TasksRead.row_fields`, and shared with the
hub's `/api/runs`: the hub cell, `ralphctl runs` and `ralphctl status` cannot
disagree about a run's progress.

`--json` emits the merged `status.json` array — in the **same order** as the
human table, with the raw ISO `startedAt` and the numeric `iterationsUsed`/
`iterationsBudget` fields kept alongside the rendered `"7/250"` string, and
both raw `approach` and `maxApproaches` numbers (either may be `null`)
alongside the rendered `approachDisplay` string. Task progress travels the
same way: raw `tasksTotal`/`tasksCompleted`/`tasksInProgress`/
`tasksValidationFailed`/`tasksFailed`/`tasksFailedValidationExhausted`/
`tasksFailedRequirementUnmet` beside the rendered `tasksDisplay` (`5/7`),
`tasksColumn` (the terminal cell), `tasksSummary`, `tasksTrouble` and issue
#15's `tasksStale`/`tasksSource` — the same field set the hub's run-list rows
carry.

#### Both meanings of a `failed` task (task 025, issue #33)

`failed` says two different things — *a verifier judged this requirement
unmet* and *the engine spent this task's validation rounds* — told apart by
the `failureKind` label the engine writes (`requirement-unmet` /
`validation-exhausted`, SPEC §5.3). Every counting surface reports which:

- the counts a summary is rendered from keep counting both under `failed`
  (so the status counts still sum to `total`, exactly as before) and carry
  the breakdown as the **sub-counts** `failedValidationExhausted` /
  `failedRequirementUnmet`, which sum to `failed`;
- the wording is one vocabulary — `1 failed (validation-exhausted)` — in
  `ralphctl status`' `tasks:` line, `ralphctl runs --json`'s `tasksTrouble`,
  the hub's TASKS cell tooltip and `ralphctl tasks`' status column;
- the plain `2 failed` phrasing is what a summary falls back to when the
  counts carry no sub-counts at all (a run whose engine predates v0.7): one
  failed task is never both counted and flagged twice;
- for a `tasks.json` written before v0.7 (no `failureKind` key anywhere) the
  kind is **derived** from the record — at/past three recorded validation
  attempts it is `validation-exhausted`, otherwise `requirement-unmet` — so
  an old plan reads the same as a labelled one instead of showing nothing.

**Sorting** (task 055, issue #9) is the CLI half of the hub run list's
click-to-sort (see “Sorting” under `ralphctl ui` below) and uses the *same*
keys, the same lifecycle orders and the same raw payload values:

- default `--sort startedAt`, i.e. **newest first** — not the run-id
  alphabetical order the registry directory listing yields;
- `startedAt`, `iterationsUsed` and `approach` sort biggest/newest first;
  the text keys (`runId`, `phase`) sort A→Z; `state`/`verdict` sort in
  lifecycle order (`starting → running → paused → finishing → succeeded →
  failed → aborted`, and no-verdict → `unverified` → `verified`); `tasks`
  sorts on the completion
  **ratio** `tasksCompleted / tasksTotal` (so `5/7` outranks `100/250`) and
  starts **ascending**, least-complete first — the runs that still owe work;
  `cost` sorts on the raw `costUSD` number, ascending first, and a run whose
  cost is unknown (no `usage` in `status.json`, nothing priced) has no number
  and sorts last;
- `--reverse` flips whichever direction the key starts with;
- rows with a missing value for the key (no `startedAt`/`approach`/plan yet)
  sort last under an ascending key and first under a descending one, so a
  just-started run appears at the top of the default view;
- ties break on run id ascending, so the order is stable;
- `--sort`/`--reverse` compose with `--state`, which filters first.

An unrecognised `--sort` key is a usage error (exit `2`).

### `ralphctl status <run-id>`

Full status (mirrors `GET /status`; falls back to the run dir's `status.json` when
the container is gone — indicated by `"live": false` in `--json` mode).

A dead run's recorded port can be taken by another run's engine. When the `runId` of the answer on the port is not
the run asked for, `status` discards it and goes on as when the API does not answer. An answer without a `runId` is
used. The limit: an engine of another installation that runs the **same run id** cannot be told apart, and its
answer is shown as this run's. The hub's live reads apply the same comparison ([`ralphctl ui`](#ralphctl-ui---port-n---bind-addr));
other `ralphctl` reads do not compare run ids.

For a run parked on a dead end, `status` prints what it asks and the commands that answer it,
from the run's `inputQuestion` (the first line is shortened here):

```
question:  dead_end (unreachable): ...; task 001 is skipped; task 002 waits behind 001
  answer:  ralphctl steer my-run 'Change the plan: in dependsOn of task 002 replace 001 with <task id>, or drop it'
           ask for a plan edit; it is made once the park is answered, so send the next command too
  answer:  ralphctl answer my-run
           the run re-reads the plan and goes on; a plan that is still stuck parks again
```

For a run with [registered callbacks](#ralphctl-on-event-run-id---exec-cmd----remove-id), and
only then, `status` adds a `callbacks` line and, with `--json`, a `callbacks` object:

```
callbacks: 2 registered, process running; failing: exit 3, 4 tries since <time>, next <time>
```

`{"registered", "process", "failing"}`: `registered` counts the run's registrations; `process`
is what [the callback process](#the-callback-process) is for them, `running`, `restarted` (this
command found it down and started it), `down` (with the reason in an `error` field beside it,
and in brackets on the line) or `not needed` (every registration of the run is idle); `failing`
lists `{"since", "tries", "last", "nextTryAt"}` for each of its commands that is failing, and is
empty otherwise. No command text is shown, and the exit code is the same as without callbacks.

A run dir whose engine never wrote a `status.json` is a run that died at
startup, and `status` says so instead of "not found" (v0.43 E.2). It asks docker
about the job container through the strict reading `rm` uses (**absent** only on
docker's explicit missing-container response for that name, as the whole of its
error output — a refusal that merely quotes the phrase is **unknown**; **exited**, **running**, and
**unknown** for a daemon that cannot say). An **exited** container reports
`state: startup_failed` with its exit code and the last 50 lines of its log,
scrubbed with the run's own secret map before any line is selected or split: `status`
asks docker for the whole log (never `docker logs --tail`, which would cut it before
the scrub), its two streams are scrubbed as docker returned them with line ends
normalised to LF on each joined text (never stream by stream, so a CR ending one
stream and an LF opening the other read as one line break, in whichever order the
join puts the two streams), each stream alone and the two
joined every supported way (stdout-then-stderr with and without a line break
between, and the same the other way round), before any edge is trimmed. What every
reading masks is carried back as source spans (the exact characters of the original
stdout and stderr, reported by the redactor as it masks, never worked out afterwards by
comparing the masked text with the original, and covering every occurrence of a
registered value, also one that overlaps another value or itself) and the spans are united: a line is hidden when any span of any
reading touches it and shown whole otherwise, so a line that only sits beside a
credential in one reading (stdout's last line, no final line break, running on into
the credential that opens stderr) stays (and every untouched line is shown, however
long the log and however far apart two masked stretches sit), and only then are the
last 50 lines taken (a secret that spans line breaks is masked whole, leading whitespace and all,
even when it opens the stderr stream, runs from the end of stdout into stderr, has
its CRLF split between the two, was written with CRLF or sits just
before the last 50 lines, and each of its lines on its own when the log docker kept
itself begins inside it); they are recorded in the run dir as
`startup-failure.json` the first time `status` sees them, and later calls reuse
the record without asking docker for the log again.

The neighbour-preservation claims above are best effort. Redaction may
conservatively mask text that is not part of a credential, such as an untouched
line next to one (for instance a stdout without a final line break, repeated
retained text or a re-encoded escaped spelling), and the tail does not guarantee
exact masking or that every untouched line is kept. That over-masking fails safe:
no fragment of a registered credential is ever shown on any status or persistence
surface.

An **absent** container
reports `startup_failed` with no log (or the one already recorded). A **running**
one reports `starting` and an **unknown** one `unknown`, neither claiming a
failure; an inspect answer that is not valid UTF-8 is malformed and reads as
**unknown** for `status` and `rm` alike. `--json` carries `startupContainer` (the four-state reading) and
`startupFailure` (`{"exitCode", "logTail", "recordedAt"}`, an empty log and a
`null` exit code when none exists). A `status.json` that exists but cannot be
read, decoded as UTF-8 or parsed is a different error (exit `3`: "unreadable or malformed") from a
run dir that does not exist ("not found"). No link in the run directory is followed, so a link in
place of `status.json` cannot be read: `status` answers from it that way, and `rm` refuses with
exit `5`.

The `state:` line names up to two markers, space-separated after the raw
state word, whenever they apply (issue #269). The first is the pause
marker (the same one `ralphctl runs` and the hub run list render): `⏸ parked for input` marks an `awaiting_input` run: the engine is asking the operator about findings (a bare `ralphctl unpause` is refused, naming `ralphctl answer`). `⏸ held on <reason> escalation` marks a run directory written by 0.35 that was holding on an incurable-finding escalation — a pause kept in memory only, so its `state`
still reads `running` and it records no `pauseReason`; 0.36 parks every
incurable finding in `awaiting_input` like the other ladder triggers. The second, `❗ escalation
undelivered`, names a run whose most recently recorded engine escalation
never reached the operator at all — every bounded delivery retry failed —
and which is still paused on that exact escalation, persisted or held in
memory. Both disappear once the park is answered (`ralphctl answer`; a `ralphctl rule` alone never releases it, it is recorded, not an answer) or, for a 0.35 run's in-memory hold, `POST /resume` releases it. `--json` carries the same facts
as `pauseMarker` (the pause marker string, `""` when none applies),
`escalationUndelivered` (boolean) and `escalationUndeliveredMarker` (the
marker string, `""` when it does not apply), on the live and on-disk
fallback paths alike.

<a id="what-waits-for-you"></a>**What waits for you.** A `waiting:` line names each thing that
waits for its supervisor, with its id, the tasks it is about, the reason, since when and what
it says, and below it the commands that answer it:

```
waiting:   0123456789ab on task 002 (validation_exhausted) since <time>
waiting:   P1 on task 001 (petition) since <time>: The export opens offline
           ralphctl amend my-run 001 "<new criteria>" --petition P1
waiting:   002-003.md on task 003 (ruling_refused) since <time>: the clause is gone
           ralphctl amend my-run 003 "<new criteria>"
waiting:   task 004 (declared) since <time>: buy the licence
           ralphctl undefer my-run 004
```

The list has four kinds of entries, in this order:

- the **park**, named by its question's id; what it says and its commands stand with the question,
  below the list;
- each open **petition**, `P1`, `P2` and so on, also while the run goes on with other tasks;
- each **refused ruling**, named by its file, until the next ruling on that task, whatever
  becomes of that one, or until it is re-pointed;
- each **deferred task that needs its operator** (`declared`, `operator_files`), from the moment it
  is deferred, and one that the run has [been idle for 6 hours](#a-wait-that-is-not-a-park) for
  (`long_wait`). This is no parked run: `ralphctl answer` has nothing to answer there.

The reasons are those of the [wake-ups](#run-callbacks-what-wakes-one-and-what-it-receives). In `--json`
the list is `waiting`, an array of `{kind, id, tasks, reason, since, text, commands}`, with `kind` one of
`park`, `petition`, `ruling` and `deferral`. `<...>` in a command is what only you can write.
`ralphctl watch` begins with the same list and [`ralphctl runs`](#ralphctl-runs) counts it. It is read from
the run's records, so it is the same when the run's engine is gone or the run is held as `exhausted`; a
ruling made then is applied by the `resume`. A run that `succeeded`, `failed` or was `aborted` waits for
nobody.

The `phase:` line carries the approach counter against its limit (task 007,
issue #16): `phase:     worker  approach 2/3`. With no `maxApproaches`
recorded (a pre-v0.6 run dir, where `GET /status` publishes an explicit
`null`) it degrades to a bare `approach 2` rather than inventing a
denominator; for a run that has not entered the review ladder yet the
approach segment is omitted entirely (it used to read `approach None`).
`--json` always carries both raw numbers, `approach` and `maxApproaches`,
the latter `null` when unknown.

On a run with spend caps (`--spend-cap`, `--spend-cap-approach`, #321), a
`spend caps:` block follows the `provisioning:` block, one indented line per
capped hat (and `total`), spend against each of its caps:
`review  $38.10 / $150 overall · $12.40 / $50 this approach`. The first figure
of each pair is what the run has spent, the second the cap; a hat with only one
level of cap shows only that level, and "this approach" is the current
approach's counter. A hat whose route bills nothing per token (a subscription,
or a route declared free) counts its list-equivalent price, so its line ends
`(notional, list-equivalent)`: the figure is what the tokens would cost at list
price, never a bill. `total` is marked when any hat is. A capped provider
(v0.40) gets its own line after the hat lines and before `total`, naming the
hats whose models run on it: `aigw-openai (worker, verify, review)  $21.40 /
$100 overall`; it is marked notional when any of its hats is, and a provider cap
no model of the lineup runs on ends `(unused, inert cap)`. `--json` carries the
same figures as `spendCaps`, one `{hat, kind, notional, label, overall,
perApproach, line}` entry per capped key (`hat` is the key; `kind` is `hat`,
`provider` or `total`, and a provider entry also has `hats` and `inert`), each
level `{cap, spend, source}` or `null` when that level has no cap, on the live
and on-disk fallback paths alike. A run with no caps prints no `spend caps:`
block and carries no `spendCaps` key.

On a plan with `phases`, a `plan:` line names the active plan phase
(PRD v0.37 F.3, #313): `plan:      phase 2/3 Wiring · gate closed`. The phase is
the earliest one whose gate is not `passed` (the last phase once every earlier
gate has passed), `2/3` is its 1-based position over the phase count, and the
gate is that phase's gate state: `closed`, `reviewing` (its phase review is
running) or `passed`. A plan without phases prints no such line. `--json`
carries `planPhase` -- `{"id", "title", "index", "count", "gate"}` on a phased
plan and an explicit `null` otherwise -- on the live and on-disk fallback
paths alike, the same object `GET /status` and `status.json` carry. The gate's
moves are also on the event stream: `phase_gate.due` (the phase review was
dispatched), `phase_gate.passed` (the gate opened) and `phase_gate.rejected`
(a rejection took the cure rung) each carry `planPhase`, `approach` and
`round`, and `phase_gate.rejected` also carries `blockingFindings`, the
blocking-finding count.

A `model:` line names the model the run is actually talking to (task 012, issue
#14) — the id **pi resolved**, as observed in its own message stream, not the
ref the operator asked for (which is `null` whenever nothing was pinned):

```
model:     amazon-bedrock/eu.anthropic.claude-opus-5  (gateway id: eu.anthropic.claude-opus-5)
```

The `(gateway id: …)` suffix appears only when the provider's own id differs
from the pi-style ref, and the whole line is omitted for a run that has not
observed a model yet (never `model: None`, same discipline as the approach
segment). `--json` carries `model` and `modelRaw`, both explicitly `null` for a
pre-v0.6 run dir — see “`model` and `modelRaw`” in docs/api.md for why the
observed id is the honest one.

An `image:` line names the job image the run is running it on (task 036, issue
#20) — the reference plus the daemon's short id for the image the container
actually got:

```
image:     ralphd:9f2c1a4b7d80  (id 0f1e2d3c4b5a)
```

The `(id …)` suffix appears only when an id was recorded, and the whole line is
omitted for a run dir that records no image (pre-v0.6), never `image: None`.
`--json` carries `image`, `imageId`, `imageSource`, `imageHash`, `imageBase` and
`imageDockerfile`, all explicitly `null` when unrecorded — the same six fields
`GET /status` serves, read from the same `host.json` record, and the same record
`resume` reproduces.

A `docker:` line (issue #297) says whether the run's containers get the host
docker socket, read from the run's `docker-access.json` record (see
`start --allow-docker`), always printed so a lost mount is visible:

```
docker:    on (host docker socket mounted -- ROOT-EQUIVALENT)
```

The other values are `off`, `off (dropped by resume --no-allow-docker)`,
`not recorded (run predates #297; a resume mounts the socket only with
--allow-docker)`, and `unreadable (docker-access.json is damaged; a resume
refuses until --allow-docker or --no-allow-docker)`. `--json` carries
`dockerAccess: {enabled, setBy, at, line}`, `enabled` `null` when nothing is
recorded, plus `unreadable: true` when a record exists but cannot be read; the hub's run header shows the same
line as its `docker` row.

A `warning:` line (v0.38 E.2, #319) appears when the run is not running
(terminal, or `exhausted`) but docker still lists running containers labelled
`ralphd.run=<run>` (under the run's recorded prefix) that a reap would take: it names their count, and `ralphctl
stop <run>` removes them. `--json` carries that count as `liveSiblings` (`0` when
none remain, `null` while the run is running or docker could not answer). Running
containers labelled `ralphd.reap=no`, which no reap removes, are counted on a
`kept:` line instead, and as `liveKept` in `--json`, present only when not zero.

Task 032 (F.6): the running engine's own version (task 030's `status.json`
`engineVersion`) rides beside the content-hash tag on this same line, tag
spelling unchanged — `image:     ralphd:9f2c1a4b7d80  (engine 0.20.2, id
0f1e2d3c4b5a)` — never a new line, and omitted the same way the `(id …)`
suffix is when there is nothing recorded to show.

Human output includes a `duration:` line: while the job is still running this
is the **elapsed-so-far** time since `startedAt` (labeled `(elapsed)`); once
the job has reached a terminal state it is the **total run time** from
`startedAt` to `endedAt` (labeled `(total)`). While an iteration is in flight,
an additional `iteration elapsed:` line shows that iteration's own elapsed
time. Both are rendered in a compact human format (`45s`, `3h 12m`, `2d 1h` —
no millisecond noise) via one shared formatting helper used everywhere
durations are shown.

Alongside the durations (task 048, issue #4) come the **absolute** instants:
a `started:` line always, an `ended:` line once the run is terminal, and — for
a vanished-container run — a `last update:` line instead. All three are local
wall clock plus the UTC offset (`2026-08-18 11:04:07 +0300`), rendered by the
same shared formatter (`ralphd.engine.state.format_local_time`) the `logs`
iteration boundaries and the hub use. `--json` is unaffected: it keeps the raw
ISO `startedAt`/`endedAt` fields for machine consumers.

The header carries four timing lines, all from one shared helper
(`ralphd.engine.state.run_timing`) that the hub's run header also renders:

```
started:   2026-09-02 09:00:00 +0200
resumed:   2026-09-02 11:00:00 +0200
wall:      3h
active:    1h 50m
```

- `started:` is the run's **original** start: `firstStartedAt`, or — for a run
  recorded before that field existed — the `ts` of the first line of
  `events.jsonl` (that one line is read, never the whole file), else the
  earliest episode start on record.
- `resumed:` is the current episode's start and is printed only when the run
  has more than one episode.
- `wall:` is the original start to `endedAt` (to now while the run is live).
- `active:` is every episode's own wall clock (each `previousEndings[]` entry's
  `startedAt` to `endedAt`, plus the current episode) summed, minus
  `pausedTotalS`. It is omitted when any episode's start is unknown.

`ralphctl runs` keeps its columns; its `STARTED` column is unchanged.

`--json` adds machine-usable duration fields alongside the existing timestamp
fields (nothing existing is removed or renamed): a top-level `durationSeconds`
(elapsed-so-far or total, numeric seconds, same rule as the human line above),
and, when `currentIteration` is present, an `elapsedSeconds` field nested
inside it for that iteration's own elapsed time. Task 022 adds
`containerGone` and, for a dangling run (below), a `sinceLastUpdateSeconds` field;
`durationSeconds` and `currentIteration.elapsedSeconds` are then measured to
the last `status.json` write instead of to *now*, so they stop growing for a
run that stopped. Task 021 (issue #31) adds the two fields the widened
dangling condition needs: `dangling` (always present — `true` for **either**
dangling shape: no container at all, or one that exists and has exited) and
`containerLiveness` (`"absent"`, `"exited"`, `"unknown"`, or `null` when the
run is live or not dangling). Task 026 added the `"unknown"` reading: with no
`docker` client on `PATH` at all the liveness probe cannot decide anything, so
it says so instead of reporting docker's own `"absent"` answer ("looked, found
no such container") for a container nothing ever looked at — `status` still
exits 0 and renders the run from disk, `containerGone` stays `false`, and the
human warning reads "has unknown liveness (no docker client here to ask)". The
same `"unknown"` reading (E.2) covers a docker client that ran but got no answer
for the container — an unreachable daemon, a permission refusal, a malformed
reply: only docker's own missing-container response is `"absent"`, so
`containerGone` stays `false` and the warning reads "has unknown liveness
(docker did not answer the inspect)". `containerGone` keeps its original narrower meaning — `true`
only for the vanished-container case — so a machine consumer written against
v0.6 reads the same value it always did; `dangling` is the field to ask about
the condition `doctor`/`repair`/auto-resume act on.

A terminal run (`succeeded`/`failed`/`aborted`) also carries an
`unconsumedSteering` field: a list of steering filenames that were still
pending when the run went terminal (task 006 -- empty in the common,
fully-consumed case, since a terminal run never reads pending steering
again). The human output does not bury this in the JSON: if the list is
non-empty, `ralphctl status` prints an extra `!! UNCONSUMED STEERING: ...`
line (bold red on a TTY) naming the stranded file(s), so an operator running
the plain human command still notices without having to remember `--json`.
The hub run-detail view shows the same fact as a `.steering-warning` banner
on the run summary card.

Human output also renders (task 003):

- `reason:` -- shown only when status.json carries a non-empty `reason`
  (the engine sets this on terminal `failed`/`aborted` states, e.g. an
  infra-fault exhaustion or an engine bug, and on budget-exhaustion grace
  reviews per task 002). Long reasons wrap across multiple lines rather
  than one unreadable line. Omitted entirely when there is no reason to
  show (still running, or a terminal state that never set one). Task 004:
  the hub run-detail view surfaces the same `reason` prominently for
  terminal `failed`/`aborted` runs as a `.run-reason` banner on the run
  summary card (mirroring the `.steering-warning` banner above), so an
  operator watching a run through the hub sees why it failed without
  fetching `--json`. Task 012 (#92): when the reason is a hat's contract
  ladder running out (no budget left to re-ask again), the text is exactly
  `'<hat>' contract violation: <errors>` -- the validator's own error(s),
  joined verbatim -- built by the ONE shared sentence-builder
  (`contract_enforcement.violation_message`) the engine itself writes
  `status.json`'s `reason` from, so this line and `ralphctl iteration
  <n>`'s `contract:` line below can never disagree about the wording.
- `deadline:` (task 007, #72) -- shown only when `status.json` carries the
  `deadlineBeatVerdict` marker task 006 added: every task in the run's plan
  was completed, the worker's own `COMPLETE` was already honoured, and the
  wall-clock deadline took the last review attempt before review ever
  rendered a verdict. `state`/`verdict` above still read the ordinary
  `failed` / `unverified` -- `verdict: verified` stays grantable by the
  review hat alone, this line does not change that ruling -- so without it
  this run is indistinguishable on screen from an ordinary failure. It
  names both timestamps the marker carries and says outright that the
  ending is not a judgement on the work:

  ```
  deadline:  the clock beat the verdict, not the work (#72): every task was
             completed and COMPLETE was honoured at 2026-08-26T06:53:15Z, but
             the deadline (2026-08-26T06:53:21Z) took the last review attempt
             before it could ever render one -- this is not a failure
             judgement.
  ```

  `--json` carries the same `deadlineBeatVerdict: {deadline,
  completeHonouredAt}` object through untouched (SPEC.md §4.2/§10.4). Absent
  entirely for every other terminal shape, including an ordinary failed run
  and a genuinely rejected last approach that happens to look similar on
  disk (see `LoopSupervisor._deadline_beat_verdict_patch()`'s own docstring
  for why that one is deliberately excluded).
- `provisional:` (task 026, PRD requirement H.2/H.3, #264) -- shown only
  when `status.json` carries the `provisionalVerdict` object task 026
  added, with `provisional: true`: review recorded an early verdict
  (`record-verdict`, task 025) and was then cut short by
  `iteration_timeout_s` with no budget or wall clock left to ask it again,
  so the run concludes decisively on THAT verdict instead of holding with
  a null verdict. `state`/`verdict` above already read the checkpoint's
  own outcome (`succeeded`/`verified` or `failed`/`rejected`) -- this line
  is what tells an operator, reading cold, that the verdict never got its
  refinement pass, and names what that refinement would have covered:

  ```
  provisional: the recorded verdict (verified) is PROVISIONAL (#264): review
               recorded it early (at 2026-09-23T15:00:00Z) and never got to
               refine it -- review's own refinement pass over its reason and
               findings before ending the iteration -- neither could run
               because the engine's iteration budget or wall clock was
               spent before review could be asked again (requirement H.2,
               #264).
  ```

  `--json` carries the same `provisionalVerdict: {verdict, provisional,
  reason, recordedAt, refinementScope}` object through untouched, and the
  hub's run-detail card renders the identical wording as a
  `.provisional-verdict` warning banner; the terminal record
  (`run-record.json`/`.md`, task 006/B.1) carries the same object under its
  own `provisionalVerdict` field. Absent entirely for every ordinary,
  fully-refined terminal verdict (see
  `LoopSupervisor._conclude_on_provisional_verdict()`'s own docstring).
- `termination:` (task 015, #46) -- shown only for a run a **signal** ended with
  no operator abort behind it, i.e. `status.json`'s `termination.class` is
  `self-inflicted`:

  ```
  termination: self-inflicted (signal 15) — no operator abort was recorded; eligible for auto-resume
               last tool call before the signal: bash({"command": "pkill -f
               ralphd-engine"}) in iteration 37
               (iterations/0037/output.jsonl)
  ```

  The evidence line is the last tool call recorded in the run's transcripts
  (`iterations/NNNN/output.jsonl`), which for the motivating case -- the agent
  killing its own supervisor from inside the container -- is the answer itself.
  This exists because the bare `reason: signal 15` this class used to print told
  an operator nothing they could act on; the `reason` now says the same thing in
  words, and this line names the class and the evidence as fields. An
  **operator** abort prints no such line: `reason: aborted by operator` already
  says it, and the operator is the one who asked. So every run that is not a
  self-inflicted termination keeps byte-identical human output. A self-inflicted
  termination is also *eligible for auto-resume*, unlike an operator abort --
  see `doctor --fix` below. A known limit: the engine keeps this class only when
  it was killed before it shut down in order; see `doctor --fix` below.
- `tasks:` -- a one-line summary of the `tasks` counts dict, e.g.
  `7/7 completed` when everything is done, or `5/7 completed (1
  in-progress, 1 pending)` when it is not, instead of a raw JSON dump of
  the counts.
- `list-equiv:` -- printed after `usage:` when the run has subscription
  traffic (a `claude-code` hat): the SDK's list price for it, e.g.
  `list-equiv: $0.4000  (subscription list price, not billed)`. It is never
  part of the `usage:` cost. On a payer-stamped run (#298) its note reads
  `(list price of subscription/free usage, not billed)`.
- `spend:` -- printed on a payer-stamped run (#298) after `usage:`, and after
  `list-equiv:` when that line is printed (a run with only metered or
  chargeback traffic has none): the same headline `ralphctl cost` opens
  with, e.g. `spend:     ~$58.65
  (chargeback, estimated); subscription: $0.00 (would be $27.17 at list)`.
  When `by payer` does not cover the whole token total (a run resumed
  across the upgrade) a `!! by payer covers N of M tokens ...` notice
  replaces it. A run without payers prints neither line.
- `usage:` -- a one-line summary of the `usage` dict, e.g. `$0.56, 625k
  tokens (planning $0.10 / worker $0.40 / review $0.06)`, instead of a raw
  JSON dump. The per-phase breakdown only lists phases that actually
  accrued usage. A cost the provider never quoted is **never** printed as
  `$0.00` (task 051, #10): a bucket marked `costStatus: "unknown"` renders
  `unavailable`, and `costStatus: "partial"` renders the priced subtotal as
  a lower bound, `$0.12+ (partial, rest unavailable)` -- the same wording
  the `ralphctl logs` footer and the hub use, because all three go through
  one formatter (`engine/state.format_cost`). A cost computed from the
  optional host-side pricing map (task 052, #10, see `ralphctl config`
  below) is marked as such and never presented as a provider-quoted price:
  `~$0.45 derived`, or `$0.56 + ~$0.45 derived` when both kinds are present.
- `degraded:` (task 013) -- shown only while the run is `health: "degraded"`,
  i.e. sitting out an infra outage (see `health`/`infraWait` in
  [api.md](api.md)). While a backoff wait is pending it names the attempt
  number, the phase, the **countdown to `nextAttemptAt`** and how much of the
  outage budget the episode has spent, with the classified error on
  continuation line(s):

  ```
  degraded:  infra outage: attempt 4 (phase worker), next attempt in 58s (at 2026-08-18T09:15:02Z), waited 52s of 4h outage budget
             error: getaddrinfo EAI_AGAIN aigw.example.internal
  ```

  Between two waits (`infraWait` back to `null` while the retry attempt
  itself runs, `health` still `degraded`) it reports the ongoing episode
  without a countdown. A healthy run prints no such line -- its output is
  byte-identical to before this line existed.
- `waiting:` -- shown only while the run waits for a provider's rate-limit
  window to reset (`rateLimitWait` in [api.md](api.md); a `claude-code`
  iteration classified `rate_limit`). It names the window type and when it
  resets, in local time:

  ```
  waiting:   rate limit (five_hour) until 2026-10-02 17:00:00 +0200
  ```

  The run is not degraded: the iteration is refunded, the deadline moves by
  the time waited and the same work re-runs at the reset (or at once, after
  `ralphctl retry`).
- `ending:` -- v0.36: a run that ended `failed` for a named cause shows it
  (SPEC.md §5.2's identifier table spells each value). A
  provider refusal (an iteration classified `refused`) ends `failed` with
  the refusal `ending`; the reason quotes the provider's error, scrubbed,
  names `PUT /config/llm` (fix the LLM profile or credentials) and `ralphctl
  resume <run-id>`, which re-runs the refused work. The rate-limit ceiling
  (`rate_limit_max_wait_s`) ends `failed` with the rate-limit-ceiling `ending`; the
  reason names the waiting done, the ceiling and the window's reset in local
  time, and `ralphctl resume <run-id> --rate-limit-wait +N` raises the ceiling
  and continues. Nothing is retried and the engine never pauses on either.
  A judging hat that produced no verdict (the peer `verdict_gate`'s reply cut
  off or empty, or `review` cut off, empty or unreadable after its contract
  ladder), still so after every `judge_retry_max` retry, is an infra fault
  under the outage budget: `degraded:` shows the wait, the hat is asked again, and a spent
  budget ends the run `failed` with verdict `unreviewed`:

  ```
  gate:      no verdict (output truncated)
  ```

  The `gate:` line is the fourth `gateRejectionEnding` value
  (`no_verdict_output_truncated`). It is not a rejection and `status` never
  says `rejected on the merits` for it: nothing is archived, no composite PRD is
  written, and the recorded review verdict stands (a review fault records none
  for that approach).
- `paused:` -- shown for a run directory written by 0.35 that is still
  `paused` on one of the retired engine pauses (a provider refusal, the
  rate-limit ceiling or a judge no-verdict), and for an operator pause. It
  names the refusal family or the ceiling and how to release it, as 0.35
  printed it (for example `paused:    provider refused (extra-usage): 400 ...`).
- `reflection:` (task 020) -- shown only when the post-terminal `reflect`
  iteration **failed** (status.json's `reflect.ok` is `false`, see
  [api.md](api.md)):

  ```
  reflection: failed (Connection error.)
  ```

  A failed reflection never changes the run's `state`/`verdict`/`reason` --
  the job is already over when `reflect` runs -- so without this line the
  only trace is `artifacts/reflection/FAILED.md` and the run dir looks
  exactly like one that never enabled reflect. A *successful* reflection
  (its `artifacts/reflection/report.md` is the signal) and a run that never
  ran one print nothing, keeping their output byte-identical to before.
  The hub run-detail card carries the same line (`.reflect-failed`).

  Two more wordings (task 016, issue #47) cover a reflection that produced
  **no verdict** because a signal was already taking the engine down
  (`reflect.ok` is `null` with a `skipped` reason):

  ```
  reflection: not attempted (signal 15 ended the engine before the reflect
              phase could start, so no reflect iteration was attempted)
  reflection: not completed (signal 15 ended the engine during the reflect
              phase, ...)
  ```

  Neither is a failure and neither leaves an `artifacts/reflection/FAILED.md`
  behind: `ralphctl stop` must not make a cleanly stopped run look like one
  whose post-mortem broke. `reflect: null`, and `ok: null` with no reason
  recorded (a pre-v0.7 run dir), still print nothing.
- `container:` (task 022, issue #8) -- shown only for an **unreachable** run
  whose status.json still records a non-terminal state (`starting`, `running`,
  `paused`, `awaiting_input`, `finishing`, `exhausted`, or the state in which
  0.35 left a run held at its deadline) while **no container
  is running** for it: the zombie condition `ralphctl doctor`/`repair` report. Printed right under the `state:` line
  (bold red on a TTY) so the operator does not have to join `state: running`
  with `(live api: False)` themselves:

  ```
  container: ralphd-myrun appears gone (no such container) -- status.json still
             records state 'running', so this run stopped without recording a terminal
             state; diagnose with `ralphctl repair myrun`
  ```

  Task 021 (issue #31) words the second dangling shape apart, because an
  exited container is still there to be inspected (`docker logs`) while a
  vanished one is not:

  ```
  container: ralphd-myrun still exists but has exited (nothing is running in it) -- status.json still
             records state 'running', so this run stopped without recording a terminal
             state; diagnose with `ralphctl repair myrun`
  ```

  For such a run the `duration:` line stops showing an ever-growing
  `(elapsed)` value -- nothing is elapsing -- and instead shows the
  **staleness**: the time since the last `status.json` write, labelled
  `(since last update)`. Any `iteration elapsed:` line is frozen at that same
  last write (`, at last update`). Every live or terminal run prints none of
  this, keeping its output unchanged.
- `auto-resume:` (task 028, issue #8) -- shown only when the auto-resume
  crash-loop guard has **given up** on this run (the run dir's
  `auto-resume.json` records `gaveUp: true`, see `doctor --fix` below):

  ```
  auto-resume: gave up after 5 attempts (max 5, last attempt
               2026-08-18T09:15:02Z): the run's container keeps dying
               without the run making progress, ...
  ```

  `--json` carries the whole record as `autoResume` (`null` for a run that
  never needed recovery, which also prints nothing here -- as does a run
  still inside the guard's backoff, since that one is still being recovered).

For an unreachable run the `tasks:` counts are computed **CLI-side** from the
run dir's `tasks.json` (task 023, issue #8): status.json itself never stores
them -- `GET /status` synthesises them from the plan -- so without this the
fallback printed `tasks: (none)` for a dead run with a perfectly readable
plan, exactly when an operator most wants to know how far it got. The same
key mapping the engine uses is applied (`total`/`completed`/`inProgress`/
`pending`/`validationFailed`, plus task 025's `failed` sub-counts, shared code
in `engine/state.py:task_counts`),
and `--json` carries the identical numbers under `tasks`. A run dir with no
`tasks.json`, or an empty plan, still prints `tasks: (none)`. Task 004 (#15):
that read goes through the hardened reader too, so a plan caught mid-rewrite
is reconstructed from the last payload that parsed and `--json` carries the
same `tasksStale`/`tasksSource` fields a live `GET /status` does (docs/api.md,
"Stale task reads") — the counts never drop to `(none)` for a file that exists
and previously parsed.

`--json` output is untouched by any of this: it still carries the full,
unsummarized `reason`/`tasks`/`usage` detail straight from status.json, plus
`health` and `infraWait` verbatim (the on-disk fallback for an unreachable
run defaults them to `"ok"`/`null`, matching `GET /status`), and `reflect`
(defaulted to `null` the same way).

### `ralphctl watch <run-id>`

Live **event stream**, not a TUI: `watch` subscribes to the run's
`GET /events?since=0` and prints one line per event as it arrives —
`[<ts>] <type> <the event's remaining fields as JSON>` — replaying the whole
run from event 0 first. Ahead of the events it prints
[what waits for you](#what-waits-for-you), also when no engine answers. With the global `--json` flag (`ralphctl --json watch
<run-id>` — it belongs to the top-level parser, so it goes *before* the verb)
each line is the raw event object instead, without that list, i.e. NDJSON a script can parse.
That flag is the only switch: the rendering does **not** depend on whether
stdout is a terminal, so piping the default output to a file or another
process still gives you the `[<ts>] <type> {…}` lines, byte for byte, and a
script that wants objects must ask for them. Read-only; Ctrl+C
stops it. There is deliberately no curses/framework UI on this path (the CLI
is stdlib-only, see SPEC § "Packaging"); the run's live task table, gauges and
cost figures are `ralphctl status`, `ralphctl tasks` and the hub (`ralphctl
ui`), which render through the shared formatters (`engine/state.format_cost`
and friends, so an unpriced total reads `unavailable` rather than `$0.0000`).

The stream is replayed from the start of the run's `events.jsonl`, which is
append-only **across resumes** — so it can contain a terminal `state` event
from an earlier episode. `watch` ends only on a terminal `state` event that
nothing in the log supersedes *and* that the live `GET /status` agrees with,
so watching a resumed run blocks until that run's real terminus instead of
exiting on the historical marker (a finished run whose engine is gone or
idling still ends immediately).

For a run without a usable [endpoint record](#reaching-a-runs-engine), `watch`
asks no engine and exits `4` at once: the message says that it could not connect
to the event stream, and gives the reason.

### `ralphctl logs <run-id> [-N[f]]` / `ralphctl logsf <run-id>`

The **whole-job console** (backed by `GET /logs`): all iterations merged in
order, following across iteration boundaries — the Jenkins-console equivalent.
**Pretty rendering is the default**; `--raw` gives the underlying NDJSON.

Syntax matches `tail`:

```
ralphctl logs <id>            # last 50 rendered lines
ralphctl logs <id> -100       # last 100 lines
ralphctl logs <id> -150f      # last 150 lines, then follow live
ralphctl logs <id> -f         # unbounded backlog, then follow live
ralphctl logsf <id>           # alias for logs -f
```

| Option | Meaning |
|--------|---------|
| `-N` / `-Nf` | tail N lines / tail N then follow (tail-style) |
| `-f`, `--follow` | follow live across iterations until the job ends |
| `--raw` | raw NDJSON passthrough (implies no rendering; for machines) |
| `--iteration n` | restrict to a single iteration's transcript |

With `--follow`, `ralphctl` reads and renders/prints each line off the open
connection as it arrives (both `--raw` and pretty modes) — it does not wait
for the underlying HTTP response to close, which for a running job only
happens once the job itself terminates. `ralphctl watch` streams the same
way (it never buffered). Redirect to a file/pager as usual if you want to
capture the live output while still watching it (e.g. `ralphctl logs <id> -f
| tee out.ndjson`).

A follow ends when the run's **current** state is terminal and the whole
transcript has been delivered — never on a marker left in the run dir by an
earlier episode. So `logs -f` on a *resumed* run (whose `events.jsonl` still
carries the previous episode's `succeeded`/`failed`/`aborted` event, and whose
`status.json` said so until the resuming engine rewrote it) keeps streaming
through the old transcript and on into the new iterations, right up to the
real terminus — the same liveness contract `ralphctl watch` follows. Unlike
`watch`, the logs path never inspected the event log for that decision, so it
was never subject to the stale-terminal early close (#13); the behaviour is
pinned by `tests/component/cli/test_cli_logs_resumed_run.py`.

For a run without a usable [endpoint record](#reaching-a-runs-engine) there is
no engine to follow: `logs -f` prints the on-disk snapshot, gives the reason on
stderr and exits `0`, as it does when nothing listens.

A follow also exits `0` when the engine ends the stream itself for another
reason: an iteration's stream (`--iteration n`) ends with its iteration, and a
held run that can be resumed (`exhausted`) ends the whole log. When the stream
is cut instead, while the run's `status.json` has no terminal state, the
command exits `4` with one line on stderr, `ralphctl: output is incomplete: the
connection to the run's API ended`. It does not reconnect; run it again. The
command reads from the HTTP framing whether a response is whole: the last chunk
of a chunked body arrived, or all the bytes its `Content-Length` declares. A
response that ends short of that, or has neither framing, counts as cut. This
holds for the followed stream and for the backlog a pretty follow fetches
first. A connection that breaks after the `0` of the last chunk, inside the line
breaks that follow it, counts as a normal end, because every byte of the output
has arrived by then.

A cut answer for a run that is over exits `0`, in every mode. Every complete
line that arrived is processed once: `--raw` prints it, and pretty mode renders
it by its usual rules, `-N`/`--tail` included, and leaves out an unfinished last
line. When the cut answer is the backlog a pretty follow fetches first, the
command shows it and does not follow further.

Interactive exit from `-f`/`--follow` (task 002):
- On a TTY, press **`q`** to stop following and return — no error, no
  extra output, exit code `0`. This never touches stdin on a non-TTY
  stdin (piped/redirected): a piped `logs -f` is never blocked waiting
  for a key that will never arrive. (The key-watcher thread closes the
  open HTTP response to unblock the main thread's blocking read; the
  main thread's exception handling around that read treats the resulting
  connection-closed error — including a bare `AttributeError` from
  Python's chunked-transfer decoder if the close lands mid-chunk — as
  the expected, non-error `q` outcome, never a traceback.)
- **Ctrl+C** (SIGINT) during a follow always exits cleanly — no
  Python traceback on stderr — at the single documented exit code
  **`130`** (the standard `128+SIGINT` shell convention), whether or not
  stdin is a TTY.
- **SIGTERM** (e.g. a plain `kill <pid>`) during a follow is handled the
  same way: no traceback, terminal left exactly as it was found, exit
  code `128+SIGTERM` (task 016).

Terminal-mode ownership (task 016): on a TTY, `logs -f` puts stdin into
cbreak mode (no echo, single-keypress reads, so `q` doesn't need Enter)
for the duration of the follow, and restores the terminal's prior mode on
*every* exit path — normal completion, `q`, Ctrl+C, SIGTERM, or any other
exception — from a context manager that wraps the whole follow loop in
the main thread. (An earlier version of this saved/restored termios state
from the background key-watcher thread instead; that thread can be torn
down by a main-thread `KeyboardInterrupt` before its own cleanup runs,
which could strand the terminal in no-echo mode after Ctrl+C. Restoration
now happens from code guaranteed to run to completion around the follow,
not from the thread that merely reads keys.)

Pretty rendering shows: iteration/phase boundary headers (number, phase, model),
assistant text as it streams, tool calls as compact one-liners, thinking
elided to a marker, per-iteration usage/cost footer, agent errors
highlighted. When stdout is not a TTY, output is identical minus color.
The footer's `cost=` field prints `unavailable` when the provider billed the
iteration's tokens without quoting a usable price (`usage.costPriced: false`,
including an implausible `$0` quote -- `usage.costZeroQuoted`, see
[api.md](api.md)) instead of dropping the field or showing `$0`.

Each tool one-liner shows the tool's salient argument (task 001), not just
its name -- generously truncated (~300 chars) so the operator can actually
tell one `bash` call from another instead of seeing nine identical
`bash() ✓ ok` lines:
- `bash` → `→ bash $ <command>` -- newlines in the command are collapsed so
  one invocation always stays one line.
- `read`/`write`/`edit` → `→ <tool> <path>`.
- `grep`/`glob`/`find`-style tools → `→ <tool> <pattern>`.
- any other/unknown tool → `→ <tool> <first scalar argument value>`
  (best-effort; whatever the first plain string/number/bool argument is).
The `✓ ok` / `✗ error` outcome is unchanged; on `✗` a short excerpt of the
tool's result is shown when one can be extracted, same as on success
(errors get a bit more room -- ~120 chars -- than success excerpts,
~60 chars, since the detail matters more when something failed).
A plain-string result is used verbatim (as before). A STRUCTURED
(non-string) result -- e.g. the standard
`{"content": [{"type": "text", "text": ...}]}` shape tool results
commonly use, including structured error payloads under an `error`/
`detail` key -- is walked for its first non-empty `text` item to produce
the same short excerpt (task 015). An unrecognized/unknown structured
shape yields NO excerpt at all: this deliberately never falls back to
stringifying or JSON-dumping the whole result object, which would dump
arbitrary structured noise into the pretty renderer instead of a short,
readable line.
This does not change what secrets can leak: redaction
(`src/ralphd/engine/redact.py`) scrubs known secret values out of the
transcript at write/serve time, upstream of rendering, so a full `bash`
command or file path shown here is exactly what a `--raw` reader already
sees -- rendering it is not a new exposure surface (see
tests/component/engine/test_secret_redaction.py, which asserts this stays true).

**Live tool start-lines (task 003) and in-place TTY rewrite (task 004).**
In a `-f`/`--follow` (live) session the invocation line above prints the
MOMENT the tool call starts (`→ bash $ <command>`, no outcome yet) rather
than only once it finishes -- a long-running tool (e.g. a multi-minute
`bash` command) is no longer silent for its whole duration.

- **On a TTY**, that invocation line is left open with no trailing
  newline (the cursor sits right after it), and once the matching
  `tool_execution_end` arrives the SAME line is rewritten in place
  (`\r` + ANSI erase-to-end-of-line, then the full text again) into the
  final `→ bash $ <cmd> ✓ ok (<excerpt>)` form -- so a finished TTY
  follow session ends up byte-for-byte identical (once those control
  bytes are accounted for) to the buffered one-line-per-tool rendering.
  If any other renderable event (streamed text, a new iteration boundary,
  another tool call) arrives before the outcome does, the open line is
  finalized with a plain newline first and the eventual outcome instead
  prints as its own short completion line (`↳ ✓ ok`), never mid-line.
- **On a non-TTY (piped) stream** there is no cursor to rewind: the
  invocation prints as a plain, complete line immediately, and the
  outcome later prints as its own short completion line (`↳ ✓ ok`,
  plus error excerpt on `✗`) -- piped `logs -f` output never contains a
  `\r` or an ANSI control byte.

In non-follow (buffered) rendering -- `ralphctl logs <id>` without
`--follow`, where the whole transcript is already in hand -- a completed
tool call still renders as exactly the single one-liner it always has;
only a call with no matching end yet (still running when the transcript
was fetched) would show just the invocation line with no completion.
Once an iteration has ended, its "done" summary line includes a `took <duration>`
field (same compact human format as `status`, computed from that iteration's
`startedAt`/`endedAt`); an iteration still in flight has no "done" line yet
(it only appears once the iteration boundary's `end` event exists), so there is
nothing to omit or fake an in-progress duration for. `--raw` mode is unchanged
by this: the underlying `ralphd.iteration` boundary events simply carry the raw
`startedAt`/(on `end`) `endedAt` fields the pretty renderer derives the duration
from.

Both boundary lines also carry an **absolute local-time timestamp** (task 048,
issue #4): the start header ends with `· started 2026-08-18 11:04:07 +0300`
and the "done" line carries `at <same format>` for `endedAt`, alongside (never
instead of) the relative `took`. A relative duration alone cannot be lined up
with anything outside the run -- an upstream outage window, a host reboot,
another run's log -- which is what these are for. "Local" means *the host's*
timezone, and the UTC offset is always printed so a pasted timestamp stays
unambiguous; one shared formatter
(`ralphd.engine.state.format_local_time`) renders every absolute timestamp
ralphd shows (this renderer, `ralphctl status`, and the hub -- which gets the
formatted string from the server rather than reimplementing the format in
JavaScript). `--raw` still emits only the ISO wire values.

**`-N` means N RENDERED lines in pretty mode, N raw events in `--raw` mode.**
The engine's `GET /logs?tail=N` (and `GET /iterations/{n}/output?tail=N`)
always trims RAW NDJSON events — that's the wire contract and it never
changes. In pretty mode a raw `tail=N` would be the wrong thing to hand the
renderer: the renderer collapses/skips many raw event types (e.g. a whole
burst of `text_delta`/`toolcall_delta` events becomes one streamed-text
block or one tool one-liner), so trimming raw events *before* rendering
produces a wildly variable, much-smaller-than-N number of *visible* lines.
So the trim is owned by different layers depending on mode:
- `--raw`: the **engine** trims (raw `tail=N`, 1 raw line == 1 line of
  output, unchanged from the wire contract).
- pretty (default): **`ralphctl` itself** trims. It always fetches the full
  untailed transcript from the engine, renders every line, and only then
  keeps the last N *rendered* lines — so `logs <id> -100` always means
  "the last 100 lines you'd actually see", full stop.
- Iteration/phase boundary headers (`── iteration N · ... ──` / the "done"
  summary line) count toward N like any other rendered line — they are not
  given special exemption.
- `-Nf`/`logsf -N` (follow + pretty with a tail): shows exactly N rendered
  lines of backlog first, then keeps following live as normal — the
  backlog fetch/render/trim happens the same way as the non-follow case,
  then a live connection picks up from there without re-showing or
  dropping a line.

**Unreachable run — on-disk snapshot (task 040).** A run's transcript lives
in its run dir (`iterations/NNNN/output.jsonl`), not only inside the
container, so `logs` no longer fails with exit `4` once the container is
gone (crashed, removed, or a finished run whose engine has exited). All
modes fall back to the same on-disk merge the engine's `GET /logs` serves
from the inside (`ralphd.log_merge`, shared with the hub's log tail), exit
`0`, and print a one-line notice on **stderr**:

```
ralphctl: on-disk snapshot: the run's API is not reachable, showing the transcript recorded in the run dir
```

- stdout is unaffected — `--raw` keeps its 1:1 wire contract (stdout is
  byte-for-byte the merge, tailed with the engine's own raw `tail=N`
  semantics), so piping into `jq`/`tee` works exactly as for a live run.
- `-f`/`--follow` (and `logsf`) print that snapshot and return cleanly with
  `… (nothing to follow)` appended to the notice, instead of dying on
  connection-refused. They do so only when nothing listens at the run's API
  (connection refused), the run has no
  [usable endpoint record](#reaching-a-runs-engine) or the run is over (its
  `status.json` has a terminal state). An API that is only slow to answer
  `GET /status`, or that fails it in another way, while the run is not over is
  followed, so a follow never exits `0` with a snapshot of a run that goes on
  behind it.
- `--iteration n` reads that iteration's transcript from disk the same way.
- A run id with no run dir is still an error: exit `3` ("run not found").
- A reachable run's output is unchanged, and nothing is written to stderr for
  it unless its followed stream is cut (above). Pinned by `tests/component/cli/test_cli_logs_dead_run.py`.

**Empty transcript (task 041).** A run whose `iterations/` dir is empty (it
just started, or it died before its first iteration was recorded) prints the
explicit line

```
(no transcript yet)
```

and exits `0`, rather than zero bytes of output — which is
indistinguishable from a broken command. The hub's log tail shows the same
wording for the same run (one definition, `ralphd.log_merge.NO_TRANSCRIPT`).
`--raw` is excluded on purpose: it is a machine contract, and an empty
transcript honestly is zero events, so its stdout stays byte-empty. Pinned
by `tests/component/cli/test_no_transcript_message.py`.

### `ralphctl iteration <run-id> <n>`

One iteration's own story: what it was, how long it took, why it ended, what it
cost, and its full transcript. `logs --iteration n` answers *what did the agent
do*; this answers *what happened to iteration n* (task 019, #18.1).

```
ralphctl iteration <run-id> <n> [--no-log]
```

| Option | Meaning |
|--------|---------|
| `<n>` | iteration number, as printed by `status` (`iteration: 17/250`), the `logs` boundary lines and the hub timeline |
| `--no-log` | header only — skip the transcript |

```
$ ralphctl iteration brisk-otter-1408 2
run:       brisk-otter-1408
=== outcome (meta.json) ===
iteration: 2  phase worker  approach 1
started:   2026-09-02 10:00:00 +0200
ended:     2026-09-02 10:17:51 +0200
duration:  17m 51s  (total)
exit:      clean exit
model:     amazon-bedrock/eu.anthropic.claude-opus-5  (gateway id: eu.anthropic.claude-opus-5)
tokens:    180,661 total (in 18, out 2,118, cache read 136,849, cache write 41,676)
cost:      $0.4231
steering:  001-focus.md

=== input (prompt.md) ===
…

=== logs (output.jsonl) ===
--- log (169 lines) ---
…
```

- **Task 020 (#81): three distinctly LABELLED regions, outcome FIRST** --
  `=== outcome (meta.json) ===`, `=== input (prompt.md) ===`,
  `=== logs (output.jsonl) ===` -- so an iteration that ended `exitCode: -2,
  interrupted: true` is readable without scrolling past the transcript. The
  hub's iteration dialog renders the identical three regions from the same
  server-side shaping (`state.iteration_detail_text`), so a fact cannot be
  labelled, ordered or worded differently on the two surfaces
  (`tests/component/hub/test_hub_iteration_dialog.py`).
- **`exit:` is the one-line verdict**, ranked from the raw signals the engine
  records (they overlap — a timed-out iteration also has an exit code): `still
  running` · `interrupted (a signal ended the iteration)` · `no-traffic
  timeout (the model never answered)` · `iteration timeout` · `error (exit N):
  <message>` · `clean exit`
  · `exit N` · `unknown`. A non-null fault classification
  (`engine/faults.py`, the reason an attempt was retried and refunded) is
  appended as `[infra fault]`/`[work fault]` — alongside the signal, never
  instead of it. One definition (`engine.state.format_exit_reason`), shared with
  the hub's iteration dialog.
- **The `model:` line names the harness too.** When `meta.json` records a
  `harness` (every iteration from v0.30 on, `pi` included), the `model:` line
  ends with `  · <harness>`, for example `model:     amazon-bedrock/eu.anthropic.claude-opus-5  · claude-code`; an iteration that recorded a harness but no
  model prints `harness:   <h>` instead. An iteration from before v0.30 has no
  `harness` field and prints exactly as it always did. The hub's iteration
  timeline row shows `<model> · <harness>` the same way, and its dialog and
  this command share the line (`state.iteration_summary_lines`).
- **The thinking or effort level rides beside the model.** When `meta.json`
  records `thinking` or `effort` (written only when the hat's bundle carries
  one), the `model:` line ends with `  · thinking: <level>` or
  `  · effort: <level>` after the harness (on the `harness:` line when there is
  no model, on its own line when there is neither). An iteration that recorded
  neither prints nothing extra. `--json` carries `thinking`, `effort` and
  `thinkingDisplay` (`""` when neither was recorded); the hub's timeline row
  shows `thinkingDisplay` beside the model and harness.
- **The log region is the pi-shaped `output.jsonl`.** For a `claude-code`
  iteration that is the wrapper's normalised events, not the raw SDK stream:
  `output.claude.jsonl` is a forensic sidecar that neither this command, the
  hub's log view nor `ralphctl logs` reads.
- **Purely on-disk, no container needed and no snapshot notice.**
  `iterations/NNNN/meta.json`, `prompt.md` and the transcript are written by
  the engine itself, atomically, at the start and the end of every iteration,
  so the run dir is authoritative for a running job and for one whose
  container is long gone alike. `duration:`
  therefore says `(elapsed)` instead of `(total)` for an iteration still in
  flight.
- **The `input` region is that iteration's own `prompt.md`**, read verbatim;
  an iteration dir that never got one (or whose file is blank) prints `(no
  prompt.md recorded for this iteration)` instead of a blank region.
- **Unknown is not zero.** An iteration dir whose `meta.json` is absent or
  truncated (a crash mid-write) prints `!! no readable meta.json for this
  iteration` and `exit: unknown` — not a row of `None`s and not a clean exit —
  while still printing the transcript that *is* there. A cost the provider
  never priced (including a quote of `$0` next to billable tokens, see
  `status`' cost rules) renders `unavailable`, never `$0.0000`.
- **`exit: error: engine iteration failure: ...`** is an iteration the *engine*
  could not carry out (a stream/OS error in the event pump, a stray
  cancellation): the loop's containment boundary records it as one ordinary
  failed iteration — an `endedAt`, no exit code, and its fault verdict appended
  as `[<class> fault]` — and the loop carries on, so this line is how an
  engine-side explosion is read back and the run itself did not end because of
  it (issue #28, `docs/architecture.md` §9). `exit: iteration timeout` is the
  same guarantee for an iteration that ran past `iteration_timeout_s`: it costs
  one iteration, never the run.
- **`cost:`/`tokens:`** are that iteration alone, through the shared
  `format_cost` (4 decimals — one iteration is small money) and token
  formatter; only counters the provider actually reported are named.
- **`steering:`** names the steering files this iteration *applied*. A note the
  iteration was handed but did not earn (it failed, was interrupted or timed out,
  so the note stays pending for the next actionable iteration — docs/api.md
  `GET /steering`) gets its own line, `<file>  (delivered, not consumed -- still
  pending)`; a clean iteration's line is the plain one above.
- **`attempts:`** appears only for a slot that was attempted more than once —
  an engine was killed mid-iteration and the resumed engine reused the number.
  The dead attempt's `prompt.md`, transcript and partial `meta.json` are kept
  under `iterations/NNNN/attempts/NN/` (oldest first) instead of being
  overwritten, and the line says how many are there so the crash is readable
  after the resume. `--json`'s `archivedAttempts` is the same count (`0`
  normally).
- **`contract:`** (task 012, #92) appears only when this iteration's own
  window in `events.jsonl` (between its `iteration.end` and the next
  `iteration.start`, or the end of the log) holds a `contract.violation`/
  `contract.agent_fault` event — a hat's payload was refused by
  `enforce_contract` at least once during this iteration's slot, whether or
  not a later re-ask within the same ladder went on to recover it:

  ```
  contract:  'worker' contract violation: $.task_id: expected string, got int
  ```

  The text is produced by the exact same shared sentence-builder
  (`contract_enforcement.violation_message`) `status.json`'s `reason` line
  is built from when the ladder never recovers and the run aborts on it —
  so a recovered iteration and a run-ending one are never worded two
  different ways for the same underlying validation error; only
  `--json`'s `contractFault.agentFault` (below) tells them apart. Absent
  entirely for an iteration whose hat never had a payload refused.
  `--json` carries the full derivation as a `contractFault` object:
  `hat`, `errors` (the validator's own list, verbatim), `attempts`,
  `maxAttempts`, `agentFault` (`true` only if the ladder ran out inside
  this iteration's window) and `text` (the same rendered sentence the
  human `contract:` line prints) — or `null` when there was no violation.
- The transcript is rendered by the same merge and renderer
  `logs --iteration n` uses, so the two commands cannot show the same events
  differently; an iteration that wrote none prints `(no transcript yet)`.
- `--json` prints the whole `meta.json` verbatim (`exitCode`, `interrupted`,
  `timedOut`, `noTrafficTimeout`, `error`, `faultClass`, `usage`,
  `steeringDelivered`/`steeringConsumed`, `modelResolved`/`modelRaw`, `verifiedTask`/`verifyOutcome`)
  plus the derived fields the human view shows: `exitReason`, `durationS`,
  `durationDisplay`, `durationLabel`, `startedAtLocal`/`endedAtLocal`,
  `tokensDisplay`, `costDisplay`, `costStatus`, `hasMeta`, `hasTranscript`,
  `transcriptBytes`, `hasPrompt`, `promptBytes`, `promptText` (the "input"
  region's raw `prompt.md` body), `archivedAttempts`, `contractFault`
  (task 012, above) and `log` (the
  rendered lines, never ANSI). With
  `--no-log` the `log` key is **absent** rather than empty — an empty list
  would claim the iteration produced no transcript.
- Exit codes: `0` · `3` run not found · `1` no such iteration in that run,
  naming the ones on disk (`run X has no iteration 47 (iterations on disk:
  1..12)`), the same code the live `logs --iteration` path returns for the
  engine's 404. Pinned by `tests/component/engine/test_cli_iteration_detail.py`.
- The three region bodies are worded ONCE, by
  `ralphd.engine.state.iteration_detail_text` (the outcome region is
  `iteration_summary_lines`, the input region is `read_iteration_prompt`, the
  logs region is the shared `log_render` output), and the hub's iteration
  dialog (task 020, `GET /api/runs/<id>/iterations/<n>`) shows those very
  regions — asserted line-for-line by
  `tests/component/hub/test_hub_iteration_dialog.py`, so the two surfaces cannot grow two
  vocabularies for the same `meta.json`/`prompt.md`.

### `ralphctl fault <run-id>`

Why this run is (or last was) in trouble — the fault **explained**, not just
classified (task 025, #18.4).

```
ralphctl fault <run-id>
```

```
$ ralphctl fault brisk-otter-1408
run:       brisk-otter-1408
fault:     infra (iteration 7, phase worker)
because:   the error text matched a known infra signature
signature: dns -- the endpoint's name did not resolve (pattern EAI_AGAIN, matched "EAI_AGAIN")
exit:      error (exit 0): request to https://aigw.internal/v1 failed, reason: getaddrinfo EAI_AGAIN aigw.internal [infra fault]
ladder:    attempt 3 (no cap: the outage budget is the stopping rule), waits so far 30s, 1m, 2m, next attempt at 2026-09-04 13:14:03 +0200
budget:    3m 30s of 4h spent waiting (3h 56m left); 5m 30s of infra waits in this run
health:    degraded (sitting out a backoff wait right now)
```

Every fact above was already on disk and nothing joined it up: `status`
printed `degraded:` with the countdown, `iteration <n>` printed `[infra
fault]`, and *which* signature fired, *how far* up the retry ladder the run
has climbed and *how much* of the outage budget is gone had to be
reconstructed by knowing `engine/faults.py`' table by heart and grepping
`events.jsonl`.

- **`fault:`** is the class the engine recorded and acted on (`infra` ·
  `work` · `signal` · `rate_limit` · `refused` · `output_truncated`), with the iteration and phase it happened
  in — read from the newest `iterations/NNNN/meta.json` that carries a
  `faultClass`.
- **`because:`** names which branch of the classifier decided it, in the
  classifier's own words: the startup watchdog fired (no LLM traffic at all) ·
  the error text matched a known infra signature · the agent reached the model
  and then failed · a signal ended the iteration after it had reached the model
  · a bare `aborted` with a clean exit ended it after real traffic, with no
  abort recorded for the run (the provider hung up mid-stream)
  · no traffic and no recognized signature (an unclassifiable no-traffic failure
  is treated as infra) · an abort/interrupt recorded for the run, which is never
  retried as an outage.
  The abort branch is worded by **what the engine can establish** (steering 004):
  `operator_abort_requested` is equally true for a `POST /abort`, a `POST
  /interrupt` and the engine giving up on its own (an exhausted outage budget, a
  `SIGTERM` from anywhere), so it says *operator-requested* only when the abort
  demonstrably arrived from outside (`_operator_abort_recorded`); otherwise it
  says an abort/interrupt is recorded and that who asked for it is not
  established, and `gave up:` quotes the recorded reason verbatim (`signal 15`)
  instead of attributing it to a person who may not exist. The *classification*
  of the abort/interrupt shapes stays deliberately coarse — an engine-side
  give-up is still `work`, because that branch's job is "never retry this as an
  outage" — which is issue #49, not this surface's business. A signal that ended
  an iteration with **no** abort recorded for the run is its own `signal` class
  (#49 part 1, task 013). A bare `aborted` after traffic with a clean exit and
  no abort recorded is `infra` — a stream the provider hung up on, retried and
  refunded, at **any** duration (#49 part 2, task 014; the duration bound this
  used to carry was retired by task 117 / steering 005 after a run's worth of
  real stream aborts landed above it and failed an approach for it).
  The provider reporting its rate-limit window as reached (a `claude-code`
  iteration's structured evidence, kept in `meta.json`) is `rate_limit`:
  waited out until the window resets, without spending an iteration or the
  outage budget. A non-transient refusal from either harness (an HTTP 400,
  401, 403 or 404 naming a bad request, rejected credentials, a missing
  permission or model, or the subscription's extra-usage refusal; or the
  `claude-code` harness refusing to start) is `refused`: not retried, and the
  run pauses for the operator.
  A final reply the provider cut off at its output-token limit
  (`stopReason: length`, or a claude-code `max_tokens`) before it carried any
  text is `output_truncated`, and `because:` says the provider cut the final
  reply off, not that the work failed. A cut-off reply that did carry text is a
  usable reply and is not a fault. The class adds no retry and no refund of its
  own.
- **`signature:`** is the row of `engine/faults.py`'s `INFRA_SIGNATURES` table
  that matched: its family (`dns` · `tcp` · `stream` · `tls` · `sdk` ·
  `http-5xx` · `backpressure` · `bedrock-stream` · `capacity`), what that
  family means, the pattern, and the exact substring it matched in the error.
  For a `refused` fault it is the row of `REFUSED_SIGNATURES` that matched,
  printed the same way (`extra-usage` · `invalid-request` · `authentication` ·
  `permission` · `not-found` · `model-not-found` · `cc-version` · `cc-cli-missing` · `cc-root` · `cc-endpoint` · `codex-gateway` · `codex-version` · `codex-cli-missing`):
  `signature: authentication -- the provider rejected the credentials
  (pattern authentication_(?:error|failed), matched "authentication_error")`.
  `(no signature matched)` for a work fault or a watchdog kill — never a guess.
- **`ladder:`** is the run's *own* recorded retry attempts (one `infra_retry`
  event each), not `infra_retry_backoff_s` re-simulated: a wait cut short by
  `ralphctl retry`, a wait clamped by what was left of the budget and reflect's
  own shorter budget all read truthfully. `attempt 3 of 6` when
  `infra_retry_max` is set, otherwise `no cap: the outage budget is the
  stopping rule` (the real stopping rule, see `status`' `degraded:` line). The
  pre-reflect delay is reported as what it is, not as a retry.
- **`budget:`** is that outage episode's spend against `infra_outage_budget_s`,
  plus the run-wide `infraWaitTotalS` when earlier outages added to it. Infra
  waits extend the job deadline, so this time never counts against
  `job_timeout_s`.
- **`waiting:`** appears while the run waits for a rate-limit window to reset
  (status.json's `rateLimitWait`), with the same wording as `status`:
  `waiting:   rate limit (five_hour) until <local time>`.
- **`paused:`** appears for a 0.35 run directory still paused on a provider
  refusal or on the rate-limit ceiling (status.json's `pauseDetail`), with the
  same wording as `status`. On a v0.36 engine either fault ends the run
  `failed` with the refusal `ending` or the rate-limit-ceiling `ending`.
- **`recovered:`** appears when the engine emitted `infra_recovered` — a later
  iteration reached the model, so the episode is over and the ladder is not a
  live one. **`gave up:`** prints `status.json`'s `abortReason` when the run
  stopped on the fault.
- **Purely on-disk, no container needed and no snapshot notice**, like
  `iteration`/`docs`/`artifacts`: `status.json`, `events.jsonl` and the
  iteration metas are all the engine's own writes, so a live run and one whose
  container is long gone read identically.
- **Unknown is not zero.** A run that never faulted prints `(no fault
  recorded)` rather than an empty block. A fault whose `meta.json` is
  unreadable (mid-write, or an iteration dir removed by hand) is still
  explained from the run's own retry events, saying where the verdict came
  from instead of inventing a branch. And when the class the engine recorded
  differs from what the error text alone implies — an abort/interrupt recorded
  for the run (by the operator, or by the engine giving up) is the usual,
  legitimate cause — the divergence is printed (`!! the engine
  recorded a different class than this error alone implies`); the engine's
  verdict is what the run acted on and is never overwritten.
- `--json` carries the whole shaping: `faultClass`, `reason`, `signature`
  (`family`/`description`/`pattern`/`match`), `iteration`, `phase`, `error`
  (full text, untruncated), `iterationDetail` (`iteration`'s own dict),
  `ladder` (`attempt`, `maxAttempts`, `attempts`, `backoffsS`,
  `nextAttemptAt`/`nextAttemptAtLocal`, `display`), `budget` (`waitedS`,
  `budgetS`, `remainingS`, `totalWaitedS`, `display`), `state`, `health`,
  `waiting`, `recovered`, `abortReason`, `notices`, `hasFault`, plus
  `summaryLines` and `text` (the human block, verbatim).
- Exit codes: `0` · `3` run not found. A run with no fault is **not** an error:
  "nothing went wrong" is an answer. Pinned by
  `tests/component/engine/test_cli_fault_explanation.py`.
- The block below the `run:` line is worded ONCE, by
  `ralphd.engine.state.fault_summary_lines`, so the hub's fault dialog (task
  026) explains the same fault in the same words: the hub's `GET
  /api/runs/<id>/fault` serves this exact document (`--json`'s shape, `text`
  included) and the badge on a degraded or failed run's card renders that `text`
  verbatim — see the `ralphctl ui` section's run-detail description.

### `ralphctl cost <run-id>`

What this run spent, **per phase and per approach**, with every kind of money
labelled (task 027, #18.5).

```
ralphctl cost <run-id>
```

```
$ ralphctl cost brisk-otter-1408
run:       brisk-otter-1408
cost:      $0.5000 + ~$1.2500 derived, partial (rest unavailable)
tokens:    40,000 total (in 1,200, out 3,400)
model:     amazon-bedrock/eu.anthropic.claude-opus-5  (gateway id: eu.anthropic.claude-opus-5)
by phase:
  planning  $0.5000           10,000 tokens
  worker    ~$1.2500 derived  20,000 tokens
  verify    unavailable       10,000 tokens
  reflect   (none)
by approach:
  1  $0.5000+ (partial, rest unavailable)  30,000 tokens
  2  ~$1.2500 derived                      10,000 tokens
legend:    a bare amount was quoted by the provider; ~ marks money derived from the host-side rate table; unavailable means tokens were billed that nothing priced
```

A run started on 0.32.1 or later with a `billing` block (#298, see `ralphctl
start --billing-payer`) also groups the cost **by payer** (abridged):

```
$ ralphctl cost deck-phase4k
run:       deck-phase4k
spend:     ~$58.65 (chargeback, estimated); subscription: $0.00 (would be $27.17 at list)
cost:      $1.2140 + ~$57.4329 derived
list-equiv: $27.1744  (list price of subscription/free usage, not billed)
tokens:    106,200,000 total (in 700,000, out 1,500,000, cache read 104,000,000)
by payer:
  Claude subscription                              subscription  57,400,000 tokens  $0.0000    list-equiv: $27.1744
    anthropic/claude-sonnet-5-5                    subscription  57,400,000 tokens  $0.0000    list-equiv: $27.1744
  AIGW gateway                                     chargeback    48,800,000 tokens  ~$58.6469  ($1.2140 quoted + ~$57.4329 derived)
    aigw-openai/openai.gpt-6-astra                 chargeback    41,700,000 tokens  ~$57.4329  (~$57.4329 derived)
    amazon-bedrock/eu.anthropic.claude-sonnet-5-5  chargeback     7,100,000 tokens  $1.2140
note:      by phase, by approach and by tier are alternative breakdowns of the same total -- do not add them up
by phase:
  ...
```

`status.json`'s `usage` has carried `byPhase`/`byApproach` buckets since
day one (`loop._accumulate_usage`, PRD req 19) and nothing rendered them:
`status` printed one headline plus a hard-coded `planning/worker/review`
parenthetical (two of which a vigilant run does not even use), and the hub's
usage card showed the raw numbers. "Which phase burned the tokens" and "how
much of this figure is actually known" meant reading JSON by hand.

- **`spend:`** (#298) comes first on a payer-stamped run: the metered and
  chargeback money as one figure (marked `~` and `estimated` when part of it
  was derived; the quoted/derived split stays in each payer row's footnote and
  in the `cost:` line), then the subscription/free bases at `$0.00` with what
  they would cost at list. A payer label used under both kinds of basis
  (its row reads `mixed`) feeds both halves: its money is spend and its
  list-equivalent goes to the `$0.00` clause. `mixed` is never printed as a
  basis there; the bases its model rows name are, else `zero-priced` for the
  `$0.00` clause. It is withheld, with a `!!` notice saying how many
  tokens `by payer` covers, when the run was resumed across the upgrade and
  its earlier iterations were never stamped. "Spend", not "you pay": a
  chargeback is not necessarily personal money.
- **`cost:`** is the headline — the *same* string `ralphctl status` and the
  hub's usage card show, produced by the one shared formatter
  (`ralphd.engine.state.format_cost`, `decimals=4` here), so a breakdown can
  never disagree with the number printed beside it.
- **`list-equiv:`** appears after `cost:` when the run has subscription
  traffic (a `claude-code` hat): the SDK's list price for it, apart from the
  cost, which stays `$0` for that traffic. The phase and approach tables gain a
  `list-equiv:` column on the rows that have one. On a payer-stamped run it
  also covers `pi` routes billed on a `subscription`/`free` basis, and its
  note reads `(list price of subscription/free usage, not billed)`.
- **`tokens:`** is the run total in full (`format_tokens`, the counters the
  provider actually reported — no zeroed cache fields are invented). Each table
  row carries that bucket's one-number token count instead.
- **`source:`** appears only when the money string does not already say where
  the money came from: `provider-priced` for a real quote, `declared free` for a
  route your `pricing.free:` patterns declare free, `no traffic` for the
  historical `$0.00`-with-no-tokens sentinel. `derived`, `partial` and
  `unavailable` are spelled by the amount itself, so they are not repeated.
- **`model:`** is the id recorded in run state (task 012), with the raw gateway
  id in brackets when it differs — i.e. the id the rate table was asked about.
  Omitted entirely for a run that never observed one.
- **`by phase:` / `by approach:` / `by tier:`** are the run's own buckets:
  phases in the engine's order, approaches numerically (`10` after `2`),
  tiers in ladder order (`trivial` < `normal` < `hard`, task 017, #68 half
  2). The tier bucket also carries an `iterations` count (how many
  iterations dispatched at that tier), the one field no other bucket has.
  A bucket that recorded nothing renders `(none)` — never `$0.00`, which
  would read like a phase that ran for free.
- **`spend caps:`** (#321) appears only on a run with spend caps: one row per
  capped hat, provider (named with its hats, `aigw-openai (worker, review)`) and
  `total` and level, columns key, `overall` or `approach <n>`,
  then `spend / cap`, so each cap sits beside its spend for the run so far and
  for every approach that has spent anything. A notional (list-equivalent)
  figure ends `(notional, list-equivalent)`. `--json` carries the same as
  `spendCaps`, `{hat, kind, notional, label, overall, approaches: [{approach, cap,
  spend, source}]}` per capped key (`kind` is `hat`, `provider` or `total`). A run with no caps has no such group and no key.
- **`by payer:`** (#298) groups the same total by whatever payer labels the
  run's profiles declared — never by model prefix, so two gateways' routes or
  a subscription and a gateway on the same `anthropic/` model land in their
  own rows. Columns: payer, basis, tokens, cost, then the list-equivalent and
  a footnote when present; each payer's model rows (keyed by the requested
  model ref) follow it, indented. A zero-priced row's cost is `$0.0000` and
  its list-equivalent says `unavailable` (or `$X+ (partial, rest
  unavailable)`) when some of its tokens could not be list-priced — what a
  `claude-code` iteration interrupted before the SDK's own figure looks like.
  The closing `note:` says the breakdowns are alternatives, not addends. A
  run recorded before payers keeps exactly the layout above.
- **`!!` notices** name the anomaly behind a wall of `unavailable`: a provider
  that quoted `$0` for billable tokens (task 049) is reported as unpriced, and
  the notice names the `pricing:` map as the remedy — the same sentence every
  other cost surface uses.
- **`legend:`** is printed only when `derived`/`partial`/`unavailable` actually
  occur, so a fully priced run's breakdown is not padded with an explanation of
  vocabulary it never uses.
- **Purely on-disk, no container needed and no snapshot notice**, like
  `iteration`/`docs`/`artifacts`/`fault`: `status.json` is the engine's own
  atomic write, so a live run and one whose container is long gone read
  identically. A forged `costDisplay`/`tokensDisplay` in `status.json` is
  always recomputed from the numbers beside it.
- **Unknown is not zero.** A run that recorded no usage at all prints `(no
  usage recorded)` rather than a table of zeros, and is **not** an error.
- `--json` carries the raw numbers plus the rendered strings: `total` and the
  `byPhase`/`byApproach`/`byTier` **lists** (each entry = that bucket's own
  counters plus `key`, `tokens`, `tokensDisplay`, `tokensTotalDisplay`,
  `costDisplay`, `costSource`; `byTier` entries additionally carry
  `iterations`), `costDisplay`/`costStatus`/`costSource` for the run,
  `model`/`modelRaw`, `sources`, `notices`, `hasUsage`, plus `summaryLines` and
  `text` (the human block, verbatim, minus the `run:` line). A payer-stamped
  run adds `payerView` (`headline`, `note`, `notices`, `columns`, `rows`, each
  row with `basis`, `costDisplay`, `footnote`, `listEquivalentDisplay` and its
  `models`); the key is absent otherwise.
- Exit codes: `0` · `3` run not found. Pinned by
  `tests/component/engine/test_cli_cost_breakdown.py`.
- The block below the `run:` line is worded ONCE, by
  `ralphd.engine.state.cost_breakdown_lines`, so the hub's cost-breakdown
  dialog (task 028, `GET /api/runs/<id>/cost`, opened by the usage card's cost
  cell) shows the same numbers in the same words.

### `ralphctl docs <run-id> [name]`

A run's own **state documents** — the prose a run leaves behind, plus the config
it was launched with (task 021, #18.2):

| Key | File | What it is |
|-----|------|------------|
| `notes` | `notes.md` (run dir) | handoff notes the worker rewrites every iteration |
| `findings` | `review-findings.md` (run dir) | the reviewer's findings that sent the run into another approach |
| `composite-prd` | `composite-prd.md` (run dir) | the PRD text the agent works from once an approach restarts |
| `job` | `job.yaml` (config dir) | effective job config as inlined at `start`, **secret values redacted** |
| `run-record` | `run-record.md` (`artifacts/`) | the engine's own terminal record, human-rendered (task 006, B.1) |
| `run-record-json` | `run-record.json` (`artifacts/`) | the JSON `run-record.md` renders from (task 006, B.1) |

```
ralphctl docs <run-id>            # which documents exist, with sizes
ralphctl docs <run-id> <name>     # one document: header block + full body
```

`<name>` is a key or the file name (`notes` and `notes.md` both work,
case-insensitively). The original `prd.md` is not in this list — it has its own
surface (the hub's PRD dialog, `GET /prd`).

```
$ ralphctl docs brisk-otter-1408
run:       brisk-otter-1408
DOCUMENT      FILE                         SIZE  DESCRIPTION
notes         notes.md                    2,914  handoff notes the worker rewrites every iteration
findings      review-findings.md          1,102  the reviewer's findings that sent the run into another approach
composite-prd composite-prd.md    (not written)  the PRD text the agent works from (written when an approach restarts)
job           job.yaml                      412  effective job config as inlined at start, secret values redacted

$ ralphctl docs brisk-otter-1408 job
run:       brisk-otter-1408
document:  job  (job.yaml)
purpose:   effective job config as inlined at start, secret values redacted
size:      412 bytes
note:      secret values redacted
--- job.yaml ---
run_id: "brisk-otter-1408"
iterations: 250
api_token: "***REDACTED***"
on_complete_cmd: "curl -H 'Authorization: Bearer [REDACTED:github.env:GITHUB_TOKEN]' https://ci"
model: "amazon-bedrock/eu.anthropic.claude-opus-5"
price_strategy: "aws"
```

The listing also carries `run-record`/`run-record-json` rows once the run has
reached `finishing` (task 006, B.1) -- absent before that, same
`(not written)` wording as `composite-prd` above.

- **`job.yaml` is redacted mechanically, on two independent bounds**, because
  the alternative — remembering not to `cat` it — has already failed twice in
  this project (see `src/ralphd/engine/redact.py`): every value under a
  secret-shaped key **name** (`api_token`, a nested `AWS_SECRET_ACCESS_KEY`,
  anything matching `TOKEN|KEY|SECRET|PASSWORD`) is replaced with
  `***REDACTED***`, and every **value** this host knows to be a secret — from
  its own environment, `~/.creds`, and the run's own staged config dir
  (`creds/*.env` — never `creds/*.vars` —, `llm-wiring.json`, `env-wiring.json`, `pi/models.json`) — is
  scrubbed as `[REDACTED:<label>]` wherever it appears, including inside an
  innocently-named key like `on_complete_cmd`. Key order, structure and every
  non-secret value survive verbatim, so the output is still the file. Output of
  this command is safe to paste into an issue; `cat`-ing the file is not.
- **Which documents exist is part of the answer.** A document this run never
  wrote is a listed row saying `(not written)`, never a dropped line; asking for
  it exits `1` and names the documents that *are* on disk. A file that exists
  but is blank prints `(empty)` — two different facts, two different words.
- **Purely on-disk, no container needed and no snapshot notice**, like
  `ralphctl iteration`: these files are written into the run dir and the config
  dir by the agent, the engine and `start` itself, so a live run and one whose
  container is long gone read identically. Nothing is written or created by
  reading (no `RunDir` construction — a viewer must not mkdir into somebody
  else's run dir).
- `--json` on the listing prints `{runId, documents: [...]}` with
  `key`/`name`/`where`/`title`/`path`/`available`/`exists`/`bytes`/`redacted`
  and **no bodies**; `--json` with a name adds `body` (already redacted — there
  is no raw back door) and `text`, the complete rendering the human view prints.
  `available: false` means the reader had no config dir to look in, which is
  not the same as the document being missing.
- Exit codes: `0` · `1` the named document is not there · `2` unknown document
  name (the message lists the keys) · `3` run not found. Pinned by
  `tests/component/engine/test_cli_run_documents.py`.
- The header block and the listing are worded ONCE, by
  `ralphd.engine.state.run_document_summary_lines` /
  `format_run_document_listing` / `format_run_document_size`, so the hub's
  **State documents** panel and its dialogs (task 022, `GET
  /api/runs/<id>/documents[/<name>]`) show the very same lines and the very
  same size/absence cells.

### `ralphctl tasks <run-id>`

Task table (or full `tasks.json` with `--json`).

**Never prints an empty plan it is not sure about (task 004, #15).**
The engine is the plan's only writer: it atomically replaces the protected
authoritative record and then the run dir's `tasks.json` view (SPEC.md
§5.1.1). A live `GET /tasks` reads the record; the on-disk path reads the
view, which can still fail to parse (a run dir from before the engine owned
the plan, a hand edit of the view, a damaged disk). A hand edit of the view
changes nothing the engine reads: its next plan write reports
`plan.external_edit_refused` and restores the view, so change a plan with
`ralphctl steer` or `ralphctl amend --reopen` instead. Two cases used to print
nothing at all; both now print the plan plus a marker on **stderr** (stdout
keeps the plain `[status] id title` format, `--json` stays a clean document):

| Case | stdout | stderr marker |
|------|--------|---------------|
| API unreachable (container gone) | the plan from the run dir | `on-disk snapshot: the run's API is not reachable, showing the plan recorded in the run dir` |
| `tasks.json` does not parse (corrupt, or a hand edit caught half saved) | the last plan that parsed | `!! stale task list: …` |
| `tasks.json` unparseable and never read before | nothing | `!! unreadable task list: …` |

The read goes through the engine's hardened reader
(`engine.state.read_tasks_doc`, `docs/architecture.md` §3), so the same
`tasksStale` / `tasksSource` fields a live `GET /tasks` carries (see
`docs/api.md`, "Stale task reads") appear in `--json` on the on-disk path too,
alongside `live: true|false`. A run id with no run dir is still exit `3`.
A reachable run with a healthy plan prints exactly what it always did, with
nothing on stderr. Pinned by `tests/component/cli/test_tasks_stale_cli.py`.

**A failed task says which kind of failed it is (task 025, issue #33).** The
status column prints `failed (validation-exhausted)` or `failed
(requirement-unmet)` — the same words the counting surfaces use, derived for a
plan written before the label existed — and the column is as wide as its widest
entry, so a plan with no failed task prints byte-identically to before.
`--json` carries the same answer per task id in `taskFailureKinds`
(`{"014": "validation-exhausted"}`, omitted entirely when nothing failed),
exactly as `GET /tasks` serves it.

**`--approach N` / `--all` read an archived approach's OWN task table (task
019, #24).** Every time the review ladder starts a new approach, the engine
copies the finished approach's `tasks.json`/`notes.md`/`review-findings.md`
into `approaches/NN/` (`LoopSupervisor._archive_approach()`,
`engine/loop.py`) before wiping the live plan for the next attempt — so the
plain command above only ever shows the CURRENT approach.

- `ralphctl tasks <run-id> --approach N` prints (and, with `--json`, carries)
  approach `N`'s own task table, read straight from
  `approaches/NN/tasks.json` through the same hardened reader as the live
  path — never recomputed from the live plan, which may be several
  approaches further on. `N` is zero-padded to two digits on disk
  (`01`, `02`, …) but taken as a plain integer on the command line. An
  approach that was never archived (including the CURRENT, still-live one)
  is a clean, non-zero-exit error naming the missing file, never a
  traceback.
- `ralphctl tasks <run-id> --all` lists every archived approach with its own
  `completed/total` summary, each counted from THAT approach's own archived
  file (never the live plan's counts repeated under a different label). An
  approach is listed exactly when `--approach N` can open it.
  `--json` carries one entry per approach with its raw `counts` dict plus
  the same `tasksStale`/`tasksSource` contract as any other read. A run with
  no archived approaches yet (including one still on its first attempt)
  prints nothing and exits `0`, with a notice on stderr — not an error: it
  has not failed an approach yet, which is good news, not a fault.
- `--approach` and `--all` are mutually exclusive with each other (each
  names a different document to read) and, unlike the plain command, always
  read the run dir directly rather than trying the live API first: an
  archived approach's files never change once written, live or dead run.

### `ralphctl steer <run-id> [message]`

Send steering. Message from arg, `--file <f>`, or stdin.

| Option | Meaning |
|--------|---------|
| `--now` | also SIGINT the current iteration so guidance applies immediately — or, if the loop is idle (between iterations, in a deferred wait, in a backoff wait), wake it instead (v0.25 task 028b, PRD requirement K.3/K.4, #267); either way this exits `0` and the printed line says which of the two happened |
| `--name <slug>` | steering file slug |
| `--list` | **show** this run's steering messages instead of sending one (task 018, #17) |

**Which engine states wake, which signal, and what each answers (v0.25 task
028c, PRD requirement K.6/K.7, #267).** `--now`'s two outcomes above are
exhaustive: **every** running iteration is SIGNALLED, whatever phase it is
in -- `planning`, `plan_review` and `review` included, exactly the same as
`worker`/`verify`/`reflect`/`steer`/`verdict_gate` always were. K introduces
**no new interrupt semantics for these three judging hats**: signalling a
running `plan_review` iteration is re-asked in place with no revision spent
(a SECOND signal in a row still falls to the pre-existing #161 policy --
a revision spent, the plan re-ingested); signalling `planning` retries in
place (`_one_planning_attempt`'s own inner loop); signalling `review`
self-loops via the pre-existing `review_interrupted` guard (requirement A,
#72). None of that is new, none of it is widened, and `--now` against one
of these three costs exactly what an interrupted iteration always cost
(#161's own accounting, PRD non-negotiable 10) -- it does **not** reach the
idle-wake path at all. Only a genuinely idle loop -- between iterations, in
a deferred wait (K.1/K.2), or in a backoff wait (K.5) -- is WOKEN instead.
Both outcomes answer `200`; `409` is reserved for a run that has already
finished (`state` terminal), checked before either outcome and before any
steering in the same request is enqueued.

The on-disk filename is always `NNN-<slug>.md`, where `NNN` is an
engine-assigned monotonic sequence (never supplied by the caller). If
`--name` already carries its own `NNN-` prefix (e.g. copy-pasted from a
prior steering filename), that prefix is stripped before appending the
engine's own, so the result is never doubled (e.g. `--name 019-steering`
does not yield `022-019-steering.md`).

Exit `0` accepted · `5` job already finished.

#### `ralphctl steer <run-id> --list`

Steering used to be **write-only**: after posting a message there was no way to
see what was queued, what the loop had already applied, or what the text said.
`--list` is the terminal view of the same history the hub's run-detail
"Steering history" panel shows — literally the same code
(`ui_server.steering_list`), so the two surfaces cannot drift:

```console
$ ralphctl steer brisk-otter-1408 --list
SEQ  STATE    ARRIVED                    NAME                MESSAGE
  1  applied  2026-09-03 11:04:07 +0000  cost-zero-quote     A quoted cost of 0 beside 500k tokens is…
  2  pending  2026-09-03 12:31:55 +0000  dont-pattern-kill   Never signal a process by pattern from…
```

* **Live-first, with an on-disk fallback.** A running job's own
  `GET /steering` answers (it is the process that decides when an entry
  becomes `applied` — once an actionable iteration that carried the note has
  finished cleanly, never merely because it was delivered, see docs/api.md); when the container is gone the run dir's `steering/`
  directory is read directly through the one shared reader
  (`engine.state.steering_entries`), and stderr carries
  `on-disk snapshot: the run's API is not reachable, showing the steering
  messages recorded in the run dir` — the same phrase `logs` and `tasks` use.
* `MESSAGE` is a one-line preview (whitespace collapsed, truncated with `…`);
  `--json` carries every entry in full — `file`, `seq`, `name`, `ts`,
  `tsLocal`, `state`, `consumed`, `bytes`, `hasBody`, `body` — plus
  `live: true|false`, exactly the shape
  `GET /api/runs/<id>/steering` serves.
* A run nobody ever steered prints `(no steering messages)`
  (`ui_server.NO_STEERING`, the hub's own wording), not zero bytes.
* `--list` is a **read**: it never touches stdin, and combining it with a
  message / `--file` / `--name` / `--now` is exit `2` rather than a surprise
  POST. Unknown run id is exit `3`; an unreachable API is *not* an error here.

Pinned by `tests/component/cli/test_cli_steer_list.py` (including a real engine steered from
the CLI: pending → applied → container gone, agreeing with the hub at every
step).

### `ralphctl rule <run-id> --file <path> [--name <slug>]`

Record an operator **ruling** — the answer channel (task 013, v0.23
requirement A.2, #224) — in response to a rejection the engine is about to
spend an approach on. A distinct command from both `steer` (discounted by
review by design) and `amend` (binds review but not verify, and is orphaned
by a replan): a ruling reaches BOTH judging hats and is keyed to the
rejection's own signature (`_review_rejection_signature`, persisted as
`status.json`'s `rejectionSignatures`), never a task id, so it survives a
replan that renumbers every task back to `001`.

| Option | Meaning |
|--------|---------|
| `--file <path>` | **required.** The ruling text. There is no positional or stdin form for this command. |
| `--name <slug>` | ruling file slug |

**`--file` is the only path in; a bare positional message is refused.** A
positional message slot has previously swallowed a ruling silently while
`--file` was ignored (#224's own named incident), so `ralphctl rule <run-id>
<text>` is exit `2`, naming `--file`, before any request reaches the network
— unlike `steer`/`amend`, which both accept a positional message.

Posts through the run's own live API (`POST /rule`), exactly the way `steer`
posts through `POST /steering` — never a second, host-side writer — so the
CLI, the hub's run-page textarea and a direct `POST /rule` all land the same
ruling into the same run-scoped, cumulative record
(`engine.state.write_ruling`/`ruling_entries`, under `<run-root>/rulings/`,
deliberately NOT the same `<config-root>/amendments/` directory `amend`
writes to — `POST /rule` is handled in-container and needs write access
there, unlike an amendment's host-only write).

Exit `0` accepted · `2` usage error (no `--file`, a bare positional message,
or an empty file) · `3` unknown run · `4` API unreachable · `5` job already
finished.

A ruling is recorded at any time and reaches both judges and planning, but it
**never releases a park** (v0.36 requirement D.1): a run `awaiting_input` stays
there until `ralphctl answer` leaves it, a [`ralphctl amend`](#ralphctl-amend-run-id-task-id-text)
ruling resolves its `dead_end` or `petition_hold` park, or `ralphctl abort`
ends the run `aborted` (v0.42 B.4).

### `ralphctl answer <run-id> [--waive <fid>...] [--accept <fid>...] [--cure-rounds K] [--replan] [--approaches +N] [--note-file <path>] [--name <slug>] | --secret-handled`

v0.36 requirement C.2 (#304): answer the findings question an `awaiting_input`
run is parked on -- the way to leave that state and carry on, besides the input
timeout (`ralphctl abort` also leaves it, ending the run `aborted` with no answer
and no timeout, v0.42 B.4). The question is `status.json`'s `inputQuestion` (also shown by the
hub's parked panel; `ralphctl status` prints what it is about and the commands
that answer it): each blocking finding has a stable id
(`F1`, `F2`, ...), its `clause`, `severity`, `curable` flag and text, plus the
cure rounds used and allowed on this approach and the approach number and
maximum.

| Option | Meaning |
|--------|---------|
| `--waive <fid>...` | waive these findings: each is written to the waiver store (`<run-root>/waivers/NNN.json`) bound to its PRD clause, so the review, verdict-gate and planning prompts all list it as an authoritative "Operator waivers" section for the rest of the run, across every replan |
| `--accept <fid>...` | accept these findings (this is also the default for a finding named nowhere) |
| `--cure-rounds K` | cure rounds to add to the current approach's allowance and cure with now; default `1` (`0` when only `--approaches` is given); `0` means the same as `--replan` |
| `--replan` | archive this approach, close its open findings and the open petitions, and plan the next one on the same workspace tree; also at a [dead end](#a-dead-end-question). With no approach left it grants one and says so. Refused beside `--waive`, `--accept` or `--cure-rounds K>=1`, with nothing written |
| `--approaches +N` | with `--replan` (or `--cure-rounds 0`): grant N approaches, then replan |
| `--note-file <path>` | record this file as a ruling (`write_ruling`); it reaches both judges and planning |
| `--name <slug>` | ruling file slug for `--note-file` |

Outcomes, in order: every blocking finding waived -> the judge's verdict stands
as `verified` and the run goes on to the peer gate or finishes; `K >= 1` -> K
rounds are added to the current approach and the accepted findings are cured at
once -- the answer is that round's authorisation, so the run does not park again
on the same findings; `--replan` or `K = 0` -> the approach is archived
and the next is planned on approach + 1 over the current workspace tree (nothing
is reset), aimed at the accepted findings, with every waiver, ruling, amendment
and steer still in force. The question and the reply name the open findings that a
replan closes: those of the question, less the waived ones, and those of the
approach whose cure is not done. They also name the open petitions, which it closes
without a ruling. Nothing but this answer archives the
approach of a parked run: the engine records it first, finishes it after a crash,
and archives nothing at a restart without that record. Refused, with nothing
written: `K >= 1` while an accepted finding is `curable: false`, since cure rounds
cannot fix it -- waive that finding, or replan. Also refused, with the park left held: waiving every blocking finding of the
final review while a petitioned task has no ruling, because a waiver of a
finding is not a disposition of a petition -- settle that task first
(`amend --waive`, `--status validated|skipped` or `--reopen`) or leave a
finding unwaived.

A **`secret` question** (`inputQuestion.kind: secret`, `trigger: commit_secret`)
is what a secret found in a commit parks the run on -- one of four non-findings parks
(the petition hold, the dead end and the unchanged-review park below are the other three; all four take `--note-file`). It has one answer:

| Option | Meaning |
|--------|---------|
| `--secret-handled` | the secret is out of the history. Refused (exit `5`, naming the commit, part and variable, never the value) while the commit scan of the offending range -- the question's `baseSha` up to the workspace's current HEAD -- still hits; once the range scans clean the park is released and the run continues at the worker. Combined with any other option but `--note-file`/`--name` it is refused; a `--note-file` with it is recorded as a ruling (`rulingFile`) once the scan is clean, and a note that cannot be recorded refuses the answer with the park held |

A **`petition_hold` question** (`inputQuestion.kind: petition_hold`, `trigger:
petition_hold`; v0.38 A.5) is what the run parks on when nothing is left to do but
petitioned tasks without a ruling and what waits behind them (dependents reached
through a chain of other dependents count as held, and a task that waits on two
petitioned tasks on different branches is listed as a dependent of both; a
pending task of a later plan phase, which waits on the open phase's closed gate
while a task of that phase is held, is listed too). It never expires. When other tasks wait
behind a failed or skipped one as well, the one park is the `unreachable` dead end below, and its
question lists the petitions too. `ralphctl status` prints the question: what the engine saw (each
petitioned task and what waits behind it), a `petition:` line for each open petition with its id,
type, obligation and evidence, and one `answer:` line for each, `ralphctl amend <run> <task>
"<new criteria>" --petition <id>`. In place of the criteria goes `--clause "<old clause>" "<new
clause>"`, `--waive "<reason>"`, `--reopen "<reason>"` or `--status validated|skipped
"<reason>"` ([`amend`](#ralphctl-amend-run-id-task-id-text)). No `answer` follows: as soon as
one of your rulings frees something that can run, the run goes on. While petitions hold everything,
it stays in the same park, and `status` prints what is still asked. A bare `ralphctl answer <run>`
settles no petition: it only has the worker re-read the plan (a hold that no
ruling moved parks again). On `answer`, `--waive`, `--accept`, `--cure-rounds` (`0` included), `--approaches` and `--secret-handled` are refused (exit `5`, nothing written); `--note-file` (with `--name`) is recorded as a ruling under `rulings/` once the answer is accepted, and the output names it (`rulingFile`; the same key in `--json`); a note that cannot be recorded is refused with the park still held, never dropped. A bare `ralphctl unpause` is refused.

<a id="a-dead-end-question"></a>A **`dead_end` question** (`inputQuestion.kind: dead_end`, with the same
`pauseReason` key the findings park uses; v0.41 A) is what a dead end parks the run on: always for an
`unreachable` plan (tasks wait behind a `failed` or `skipped` one and nothing else can
run), and for a task that used up its validation attempts (`validation_exhausted`), for no progress (`stagnation`), for a task graph that faults a second time in one approach (`no_selectable`), and for planning that brings no acceptable plan (`plan_not_accepted`). `ralphctl status` prints it: a `question:` line with the kind and what the engine saw (which
tasks wait, and behind which; with petitions that hold the rest of the plan, a `petition:` line for each), then one `answer:` line for each command that answers it,
with the run's and the tasks' ids in place and a `<blank>` for what you decide. The same is
in `inputQuestion` (`deadEndKind`, `tasks`, `waitingTasks`, `deadTasks`, `saw`, `commands`,
`text`), and it never expires. An `unreachable` plan is never reviewed. Rule on a dead task
(`ralphctl amend <run> <task> "<new criteria>"`, `--clause`, `--reopen "<reason>"` or `--waive
"<reason>"`): the run goes on by itself as soon as something can run, and a run that is still stuck
stays in this park with its question brought up to date. Or have the plan changed
(`ralphctl steer <run> ...`) and then run `ralphctl answer <run>` with no options: the park is released and the
worker re-reads the plan (a plan that is still stuck parks again). An edit of the run dir's
`tasks.json` is ignored and restored, never a repair. `ralphctl abort <run>` ends the run `aborted` with no answer. To a `validation_exhausted`
question a bare `ralphctl answer <run>` means: go on without that task. What does not depend on it
runs; then the run parks on what waits behind it (`unreachable`), or is reviewed. It does not ask
about that task again by itself, and the answer does not open a pre-review gate that waits for it.
A `no_selectable` question (a `dependsOn` cycle or an edge to a task that is not in the plan, for
the second time in one approach; the first only replans it) names the faulty edges. To it a bare
`ralphctl answer <run>` means: replan the same approach once more. Nothing has to be repaired first.
A no-progress question comes after three worker iterations in a row without progress, and
names the open tasks (a `no_selectable` question names faulty edges instead).
To it a bare `ralphctl answer <run>` means: go on in the same approach, with a fresh count. It also
comes when a task split off another one used up its own progress budget
(`inputQuestion.splitChild`, with what it used); then the same answer gives that task one more
budget of the same size too. A ruling on an open task (`ralphctl amend`) ends this park as well, with
the same fresh count, and one on the split task gives it the same budget.
A `plan_not_accepted` question comes when planning was sent a plan back `contract_retry_max` times
(default 2) and the next one was rejected too, or when three planning sessions in a row were cut
short or died without a plan. It names no task, and `status` prints a `finding:` line for
each finding of the newest rejected plan (`inputQuestion.planFindings`; of very many or very long
ones the first 60,000 bytes, and how many are left out). To it a bare
`ralphctl answer <run>` means: plan again with a fresh bound. Planning reads those findings, the
text of `--note-file` and a `ralphctl steer` sent before. `--replan` is refused there, because there
is no plan to archive.
To each of the others `ralphctl answer <run> --replan` (or `--cure-rounds 0`) means: archive this
approach and plan the next one on the same workspace tree, as at a findings park; it takes
`--approaches +N`. On `answer`, `--waive`,
`--accept`, `--cure-rounds K>=1`, `--approaches` without a replan and `--secret-handled` are
refused (exit `5`, or `1` beside `--replan`; nothing written); `--note-file` (with `--name`) is recorded as a ruling
under `rulings/` once the answer is accepted, and the output names it (`rulingFile`; the
same key in `--json`); a note that cannot be recorded is refused with the park still held,
never dropped. `ralphctl status`
also shows the setting (`dead end:  pause (source flag)`) and the dead end in progress.

A **`verified_unchanged` question** (`inputQuestion.kind: verified_unchanged`,
`trigger: verified_unchanged`; v0.38 B.2) is what the final review parks the run
on when it would be dispatched on the review state key (workspace HEAD plus the
sorted `(task id, status, settled)` triples) a deferred VERIFIED already judged,
whichever of the `worker -> review` edges (`verdict_ready`,
`blocked_with_failures`) entered it; a plan that holds a blocked task takes
none of them (it is an `unreachable` dead end, never reviewed). The final peer verdict gate parks the
same way (`judge: verdict_gate`) when it would be dispatched on the key its own
earlier verdict judged, whatever the budget now allows: the key is compared
before the budget, so a cure-round top-up, `ralphctl budget <run> --iterations`
lowered to the iterations already used, or a passed deadline still parks it
rather than holding `exhausted` (an abort still ends the run), and the park
keeps holding with no budget left, re-parking on each release with nothing
changed. To spend a cure round on a rejection the gate already returned, answer
the gate's own operator-input park (`ralphctl answer <run>`, optionally after
`ralphctl budget <run> --cure-passes`): the cure edge is taken without
dispatching the gate again. A phase review is never parked.
The key alone decides: a blocker that went away without changing the key (a
steering message since consumed, a review-cure or steering origin marker cleared)
still parks, and the remembered VERIFIED is never taken in place of a review.
It never expires, and `inputQuestion.heldTasks` and `inputQuestion.text` name the
non-terminal tasks that held that VERIFIED and what blocks each (`heldTasks` is
empty when no task is non-terminal any more). What blocks a task is its own
`dependsOn` entries that are not yet satisfied -- an unfinished prerequisite, a
dead or unsettled petitioned one, or an unknown id -- never a dependency that is
already satisfied. Change something
first (an `amend` ruling on a blocking task, or a commit), then run `ralphctl
answer <run>` with no options: a changed key dispatches the review, an unchanged
one parks again. A change that leaves a task waiting behind a failed or skipped
one (an `amend <task> --status skipped` on a task others depend on, say) makes the
plan unreachable: it is a dead end (`dead_end.detected`, then the
dead-end park), and neither the review nor the peer verdict gate is dispatched. On `answer`, `--waive`, `--accept`, `--cure-rounds` (`0` included), `--approaches` and `--secret-handled` are refused (exit `5`, nothing written); `--note-file` (with `--name`) is recorded as a ruling under `rulings/` once the answer is accepted, and the output names it (`rulingFile`; the same key in `--json`); a note that cannot be recorded is refused with the park still held, never dropped. A bare `ralphctl unpause` is refused.

Posts through the run's live API (`POST /answer`, docs/api.md), the same route
the hub panel's `POST /api/runs/<id>/answer` proxies to; all three reach the one
writer `LoopSupervisor.answer`, which emits `input.answered`. Exit `0` accepted
· `1` an unknown finding id, `--replan` beside another choice or other malformed answer (`422`) · `2` usage error
(an empty `--note-file`, a bad `--approaches`) · `3` unknown run · `4` API
unreachable · `5` refused (`409`: the run is not `awaiting_input`, or a refusal above).

**A park waits.** Nothing is done to a parked run because time passed (v0.46):
no park has a default action, `inputQuestion.expiresAt` is `null`, and the run
is not cured, replanned or archived until somebody answers. A restart keeps the
question, and the time spent parked does not count against the run deadline.
`input_timeout_min` (default `60`, in minutes), set in `~/.ralphd/config.yaml`
(`ralphctl config set input_timeout_min N`), per run by `ralphctl start
--input-timeout N` and live by `ralphctl budget <run> --input-timeout N|+N`, is
the delay of the first reminder below. A park an older engine wrote may carry an
expiry; it does nothing.

**Notifications of a parked run (v0.36 requirement E.4).** With a `notifier_url`
configured, a park sends one message (run id, judge, trigger, each finding's
clause with a one-line summary and the exact `ralphctl answer` command lines),
then the [reminders](#reminders-of-a-parked-run) (SPEC.md §12). A notifier that
errors, or none at all, never holds or fails the run.

<a id="reminders-of-a-parked-run"></a>**Reminders.** A run reminds for as long as
anything [waits for you](#what-waits-for-you), in every state of a live engine:
while tasks run, while it waits for a deferred task or for its endpoint, in an
operator's pause and in a park. The first reminder comes `input_timeout_min` after
the oldest item began to wait and each further gap is twice the one before it, up
to 24 hours (60, 120, 240, 480, 960 minutes, then every 24 hours); with
`input_timeout_min: 0` there is one every 24 hours. There is one series for the
run, not one for each item. Each reminder is an `input.reminder` event, whose
`items` name everything that waits by its id, one
[wake-up](#run-callbacks-what-wakes-one-and-what-it-receives) of reason
`reminder`, and one message to `notifier_url` with the commands. A new item joins
the series and does not restart it; the series ends when nothing waits any more,
and the next item then starts a new one. A restarted engine goes on with the
series: whatever fell due while it was down is one reminder, and the gap runs
from then. A changed input timeout moves the first reminder while none has been
sent. A `long_wait` counts from its own wake-up, after the 6 hours.

A park a plan phase's gate raised (the phase review or its peer gate, SPEC.md
§4.2) carries `inputQuestion.planPhase` and is answered the same way, inside
that phase: `--cure-rounds K` (K >= 1) cures the accepted findings in that
phase, waiving every blocking finding sets its gate `passed`, and
`--replan` archives the approach and plans the next.

A `last_cure_pass` park (`--confirm-last-cure-pass`, table above) is answered the same way, with one difference: `ralphctl answer <run>` with no `--cure-rounds` starts the one round that is left and grants none, because the question asked for exactly that.

`--no-operator-input-needed-pause` (job.yaml `operator_input_needed_pause:
false`) is still accepted and has no effect: every run parks and waits.
See [Settings of things that are gone](#settings-of-things-that-are-gone).

### `ralphctl amend <run-id> <task-id> [text]`

Record your **ruling** on a task. This is the one channel for rulings about
tasks, and it is how a worker's petition is answered. A steering message never
reaches the review or the verifier; a ruling does.

| Command | Meaning | Status it takes |
|---------|---------|-----------------|
| `amend RUN TASK "new criteria"` | these are the criteria now | any |
| `amend RUN TASK --clause "old clause" "new clause"` | this one clause changes, the others stay | any |
| `amend RUN TASK --clause "old clause" --waive "reason"` | this one clause is waived, the others stay | any |
| `amend RUN TASK --waive "reason"` | the whole task is waived | any |
| `amend RUN TASK --reopen "reason"` | do it again as it is written | `failed`, `petitioned`, `skipped` |
| `amend RUN TASK --reopen --file <f>` | do it again by the new criteria in the file | `failed`, `petitioned`, `skipped` |
| `amend RUN TASK --status validated` or `skipped` | move the task there; the reason is optional | `petitioned` |

| Option | Meaning |
|--------|---------|
| `--petition ID` | the petition that the ruling answers (`P3`); required for a task that has an open one |
| `--file <f>` | read the text (criteria, clause or reason) from a file instead of the trailing argument |
| `--approach N` | stamp the ruling with approach N instead of the run's own current approach; for a task, one that is over is refused |
| `--force` | record new criteria or a `--waive` for the judges although the task is not in the plan; it overrides no other check |
| `--wave` | record a **wave-scoped** ruling, which names no task; see below |
| `--repoint SEQ` | give a recorded ruling (its `SEQ` in `--list`) another target; see below |
| `--to TASK_ID` | the new task of `--repoint`; use `--wave` instead for the wave |
| `--list` | **show** this run's recorded rulings instead of recording one |

**What the engine does with it.** The command tells a live engine at once. A run that is parked, or
that waits for a deferred task, takes the ruling then (if it could not be told, within 30 seconds);
while a hat is at work it does so at the next step boundary, which is before a hat
is dispatched and before its result is taken. With no engine up the command says that the ruling
is recorded and waits: the engine applies it when the run is resumed. `--json` has the same: `engineNotified`,
`applied` once the engine decided on it, and `parked` (the question's `questionId`, `kind`,
`deadEndKind`, `trigger` and `saw`) while the run is still parked. A ruling that the engine refuses at once
stays recorded as refused, and the command exits `2` with the reason. In one write it changes the task, closes the petition with the
ruling's file, and records that file. New criteria, a changed or waived clause
and `--reopen` send the task back to `pending` with its attempts reset. `--waive`
settles it: the task is `skipped (waived)`, its dependents and the gate of its
phase go on, and a deferral of it ends. Waiving the one clause that is left is
waiving the task. Each ruling is applied once, whatever
restarts or is repeated.

**It ends the park that it resolves.** A `petition_hold` or `dead_end` park (but
`plan_not_accepted`, which has no task to rule on) ends by itself, with no `answer`, as soon as something can run
again. A run that is still stuck stays parked: the command says so, and the question is
brought up to date without waking you again. No ruling ends a park on findings, on a secret or on an unchanged state.

**On a task that is open** (waiting, deferred, in progress or waiting for its
verifier) new criteria, a changed or waived clause and a waiver do the same, and
nobody stops the hat at work. What it reports about the older criteria is then not
taken: the task is neither completed, validated nor failed by it, and no attempt is
used up. Its commits stay, and so does a deferral, until it ends or `undefer`. A task
that a cure pass opened again does not return to its earlier status after a ruling,
and a part of a split task gets a fresh progress budget. No review and no gate ends the
run or opens a phase while a task that a ruling sent back to work is not done.

**On a task that is done** the ruling moves nothing: the record shows the new
criteria, which the review and the verdict gate read from their next prompt on.

The text is the trailing argument, `--file <f>` or stdin, and may not be empty
(`--status` needs none, and `--reopen` reads no stdin).

**A ruling is bound.** Its file names the approach, the task, the petition and,
with `--clause`, the clause. For a task with an open petition a command without
`--petition` is refused, and prints itself with the right id, ready to run.

**`--clause`** takes one whole clause of the task's criteria: an item of a
marked list, or else a sentence. Waiving the other items leaves the last one an item,
named as before. White space and the mark at its end do not
count; everything else does. The clause must occur there once. Otherwise the
command prints the task's clauses and records nothing.

**What is refused** exits `2` with the reason and records nothing: a petition
that is closed already or is about another task, an approach that is over, a task
that is not in the plan, a clause that is not there once, and a status that the
form does not take. The engine checks the ruling again when it applies it: see
[a refusal the engine makes later](#a-refusal-the-engine-makes-later).

**A repeated command** records nothing new and exits `0`: it says that the ruling
was already applied, or already recorded while the engine has not applied it yet,
and names its file. One that was not applied yet is checked again against the
task as it is now, and refused when it no longer fits. The same words are a new
ruling when they answer another petition, when the task has failed again since
they were applied, or when another ruling on the task came between. Two commands
at the same time get a file each.

**Your text is never refused for how it is worded.** If new criteria break a rule
of the plan's lint, the command prints a note and records them as they are.

**What the checks read.** The command first prints the task's title and status. It
reads the run's [task record](#where-task-status-lives), or asks the live engine
(`GET /tasks/<id>/status-ruling`, read-only) while that holds the record. When the
record cannot be read and no engine answers, as after a killed container, every
form but `--status` is checked against the run dir's copy, and the command says
so. A run that has no plan yet takes new criteria and a `--waive` for any id.

A ruling is recorded on the host, so it needs no engine. For a run without a
usable [endpoint record](#reaching-a-runs-engine) it is recorded and the command
exits `0`; only the call that tells the engine at once is left out.

`--approach` defaults to the approach in `status.json`; if the run has none yet,
the ruling carries no `approach:` line and counts for the plan it names a task of.

#### `ralphctl amend <run-id> --wave [text]`

A **wave-scoped** ruling (task 017, D.7, #196): the reserved target
`engine.state.AMENDMENT_WAVE_TARGET` (`"WAVE"`) is written as the ruling's
`task:` header in place of a real task id, through the exact same
`write_amendment` writer as every other ruling kind — there is no second
on-disk shape, just a task id that is never a real one. #196 is the incident
this closes: a replan restarts task ids at `001`, so a ruling written against
a task id can be orphaned the moment the id it named stops existing; a
wave-scoped ruling has no task id for a replan to make disappear in the first
place. `ralphctl amend <run-id> --list` renders a `SCOPE` column reading
`wave` for this kind and `task` for every ordinary task-scoped ruling (and
`"scope": "wave"`/`"scope": "task"` in `--json`), the same `amendment_entries`
reader every other listing column comes from.

`--wave` is a criteria-ruling target only (no `--clause`, `--petition` or
`--reopen`) — it carries the ruling text (or
`--file`/stdin) exactly like the default form above, `--waive` still means a
full waiver rather than a text replacement, and `--approach` still stamps or
defaults exactly as described above. Combining `--wave` with a task id,
`--force` (there is no plan-membership check to override, since there is no
task id) or `--status` (a status ruling names one task's `status` field,
which a wave has none of) is a usage error, exit `2`, before any file is
written. Binding this scope to review and the peer verdict gate
unconditionally, whatever the current approach, is D.8 (task 018) — this
command only records the ruling and shows its scope; see
`LoopSupervisor._operator_amendment_review_context` for the binding logic
itself once that task lands.

**An orphaned ruling escalates, and shows without reading `events.jsonl`
(task 020, D.11, #196).** When a replan removes a task-scoped ruling's own
target from the current plan, `_operator_amendment_review_context` still
renders it BINDING (D.9/D.10) but also emits `amendment_target_not_in_plan`
and, whenever a notifier is configured, sends one notification naming the
affected ruling(s), their old target task id(s) and the current approach
number — the same `self.notifier` path E.3/E.5 already use, never a second
channel. `ralphctl amend <run-id> --list` shows the same fact directly, with
no event log to parse: a `STATE` column (`_amend_entry_is_orphaned`) reads
`ORPHANED` for a task-scoped ruling whose `taskId` is absent from this run's
current `tasks.json` (`_amend_orphaned_task_ids`, the same read-only,
host-side `read_tasks_doc(persist=False)`) and `-` otherwise — a wave-scoped ruling is never orphaned (D.7/D.8),
and a run with no `tasks.json` at all yet shows `-` for everything, exactly
the review-time carve-out. `--json` carries the same fact as a boolean
`"orphaned"` key on each entry.

#### `ralphctl amend <run-id> --repoint <seq> (--to <task-id> | --wave)`

Re-address an ALREADY-RECORDED ruling — found by the `SEQ` number `--list`
already shows — to a live task id or to the wave scope, with **no hand-edit**
of the file under `config_root(run_id)/amendments/` (task 021, D.12, #196):
the amendment-analogue of `steer task-update`'s `dependsOn` rewrite, so an
orphaning D.11 escalates to the operator has a one-command fix rather than a
text editor. Goes through `engine.state.repoint_amendment` — the same file's
`task:` header line is rewritten in place and the file itself is renamed
(`NNN-<old-target>.md` → `NNN-<new-target>.md`, same `NNN`) — never a second
writer alongside `write_amendment`; `mode:`/`status:`/`clause:`/`ts:`
and the ruling text are untouched. With `--to` the ruling is bound to the approach
in force (or `--approach N`), whose plan holds the new target. A ruling that the
engine refused is checked anew at its new target, under a new file name
(`NNN-<target>_2.md`) when the target keeps the id.

A ruling that was applied cannot be re-pointed: record a new one (exit `2`, nothing
changed). Any other can, also one that answers a petition. A petition belongs to
one task, so the ruling names it no longer at its new target, and the command says
that the petition is still open and waits for a ruling. Where the new target has
an open petition itself, name it with `--petition <id>`; without it the command is
refused and prints itself with the id. A `--clause` ruling goes to the wave, or to a
task whose criteria hold its clause once; otherwise the command prints that task's
clauses and changes nothing. A `--status` ruling goes to no task but a
`petitioned` one.

`--repoint` is a distinct mode of its own, like `--list`: combining it with a
task id, text, `--file`, `--waive`, `--status`, `--clause`, `--force` or `--list` is a
usage error, exit `2`, before any file is touched. It needs EXACTLY one of
`--to <task-id>`/`--wave` as the new target — neither, or both, is a usage
error. `--to <task-id>` is refused, exit `2`, naming the id, when that id is
not in this run's CURRENT plan — a re-point must not itself
manufacture a second orphaning; `--wave` carries no such check, mirroring the
ordinary wave-scoped write path. A `SEQ` with no recorded ruling at all is
refused, exit `2`, naming the missing sequence number.

#### `ralphctl amend <run-id> <task-id> --reopen ("<reason>" | --file <ruling>)`

Do a `failed`, `petitioned` or `skipped` task again (v0.42 B.3). With a reason
the task is done as it is written: its criteria stay. With `--file` the file is
the task's **new criteria**: the engine writes it into the task's
`successCriteria` with a fresh `criteriaFingerprint`/`criteriaOfRecord`. Either
way it moves the task to `pending`, resets its `validationAttempts` to `0` (the
spent count stays on the record as `priorValidationAttempts`), and drops
`failureKind` and `tierLadderExhausted`. No edit of `tasks.json` does that (below).
A second exhaustion after the reopen is a new dead end and is detected again.

`ralphctl` records the ruling on the host as `mode: reopen`,
or `mode: as-written` with a reason
(the same writer and `--list` listing as every other ruling) and then, as for every form, rings
`POST /reopen` once, best effort; an engine that cannot be reached applies the
ruling in the next slice of its wait, at its next step boundary or on its next start. A ruling applied on that
start ends the park that it resolves before the run resumes, so the run carries on at the
worker with the reopened task, never at review. The engine decides a ruling
once, across restarts too.
Review and the peer verdict gate are handed a reopen ruling as the task's
criteria only once the engine applied it.

`--reopen` takes a task id and a reason or `--file`, not both (exit `2`: neither of
them, no task id, `--clause`, `--waive`, `--status`, `--wave`, `--list`, `--repoint`).
On any other status the command is refused, naming the status, and nothing is
recorded: `ralphctl amend run-1 003 --reopen --file r.md` on a `validated` task
exits `2` with `reopen refused: task 003 is 'validated' ...`.

An edit of the run dir's `tasks.json` by hand is not a fifth way to change the
plan. That file is a read-only view of the engine's own record, and the engine
never reads it back. Immediately before it next refreshes the view (every plan
write), it compares the view with the previous authoritative plan; on a
mismatch it emits one `plan.external_edit_refused` event whose message names
`steer` and `amend --reopen` (and lists the task ids that differed), tells the
operator through the configured notifier best-effort, then restores the view
from the authoritative plan. The edit is reported whatever the view holds: a
view that does not parse, or parses to something that is not a plan (`"tasks":
null`, a bare list, entries without a usable `id`), still produces the event,
with `viewReadable` false when the view is not a JSON object and only the task
ids that can be named. An ordinary refresh with no edit emits nothing.
The event is on the run's `events.jsonl` (and `ralphctl logs`'s event stream).

#### `ralphctl amend <run-id> <task-id> --status <status> [reason]`

For a `petitioned` task only (v0.46): the ENGINE itself moves the task's `status`
field to `validated` or `skipped`, at load time and at every later worker/review
step boundary. The ruling says nothing about `successCriteria`. Its file has
`mode: status` and a `status: <status>` header line, and is written by the same
writer as every other ruling.

Any other `<status>`, and a task in any other state, is refused with exit `2` and
no file (`superseded` with the remark that only the engine sets it). To do a dead
task again use `--reopen`; to go on without it, `--waive`. The trailing text or
`--file` is an OPTIONAL reason, never read from stdin.
Combining `--status` with `--waive` or `--clause` is a usage error (exit `2`): a ruling is
exactly one kind, never two at once.

Applying the ruling to `tasks.json` is NOT this command's job —
`ralphctl amend` never WRITES to the run dir at all, only to `config_root` (it
does read `tasks.json`/`status.json` there, read-only, for the echo and
`--approach` default described above — task 036, #168). The engine applies it
(`LoopSupervisor._apply_operator_status_rulings` →
`engine.state.apply_amendment_status_rulings`) once, at the next worker or review
step boundary of the LIVE run or at its next start,
so a ruling recorded while the container is up takes effect without a restart
(GH #209 defect 6, which is what made this true: before it, the applier ran
once per episode and a ruling on a live run changed nothing at all, since
`mode: status` entries are deliberately kept out of review's prompt context
too). It is checked against the same declared task-status transition table
every other status move is checked against.

**The record-time check (v0.38 C.1).** Before it writes anything, `--status`
loads the run's authoritative task record and asks the engine's own legality
check (`engine.state.task_status_change_refusal`, the same function the
engine applies at apply time). An illegal ruling exits `2` with the engine's own
reason and the task's current status, and **no ruling file is written**. The
engine still applies a `--status` ruling that an older `ralphctl` recorded for a
task in another state, where its transition table takes the move.

<a id="where-task-status-lives"></a>**Where task status lives.** Task status is authoritative in
`~/.ralphd/configs/<run>/record/tasks.json` (the `record/` directory of the
run's config dir, the engine's protected copy). The run dir's `tasks.json` is a
**mirror** of that record, kept in sync on every write and what `ralphctl
tasks`, the hub and the agents read. The check reads the record, never the
mirror: the mirror is agent-writable and can lag the record, so it never decides
a refusal. While a live container holds `record/` unreadable from the host
(root-owned 0700 until the container exits), the host has no authoritative
status to check against, so it asks the live engine
(`GET /tasks/<id>/status-ruling`, read-only): the engine reads its own record,
applies the same legality check, and an illegal ruling exits `2` with the
engine's reason and no ruling file, exactly as when the host reads the record.
If the engine cannot supply that decision (no usable endpoint record, unreachable, an
older engine without the route, an engine that cannot read its own record
current and answers `503`, or an answer not marked `authoritative`) `amend` fails with a
non-zero exit (`4` unreachable) and records **nothing**. A task the record holds
with a `null` (or otherwise non-string) status is refused as `illegal
transition`, never mistaken for an unknown id; an id the record does not hold
exits `2`, even when the run dir's mirror still names it; retry once the engine
answers or the container has exited and released `record/`. A run with no `record/` mount (started before the mount
existed) is checked against the record the engine keeps in the run dir's
`.tasks-protected/`, or against the run dir's `tasks.json` when that is the
only record the run has.

<a id="a-refusal-the-engine-makes-later"></a>**A refusal the engine makes later.**
The engine checks every ruling again when it applies it, because the run can have
moved on since. It refuses one for a petition that is closed or about another task,
one that does not name the open petition of its task, one for an approach that is
over, also when it was given in time and the run replanned before it was applied,
one for a task that left the plan or for a clause that is gone,
a `--reopen` of a task in another state, and a `--status` that the task's status does
not allow. A refused ruling changes nothing: the petition stays open, no judge is
shown the ruling, and an earlier ruling on the task stands. The engine emits one
`amendment.refused` (the ruling `file`, the `taskId` and the `reason`), which
[wakes you once](#run-callbacks-what-wakes-one-and-what-it-receives) with the reason
`ruling_refused`. `ralphctl amend <run-id> --list` then
shows that ruling with `refused: <reason>` ahead of its text in the `RULING`
column (and `"refused": "<reason>"` in `--json`, `null` otherwise), and
`ralphctl status` has it in its [waiting list](#what-waits-for-you) (and in
`refusedRulings` in `--json`) until the next ruling for that task is recorded,
whether that one is applied, refused or still waits for a resume. "Next" is the
order rulings are recorded in (the ruling file's sequence number): an older
ruling applied after a later one was refused does not end the later one's entry.
The run [reminds](#reminders-of-a-parked-run) of it meanwhile. The refusal
is final: to have the ruling after all, give it again, or `--repoint` it.

`ralphctl amend <run-id> --list`
shows a recorded status ruling as `status  -> <status> (<reason>)` in the
table (and `mode: "status"` / `status: "<status>"` in `--json`), the same
reader as every other ruling kind.

**Why this is unforgeable, and why that's the whole design.** `ralphctl amend`
runs on the HOST and writes directly into `config_root(run_id)`
(`~/.ralphd/configs/<run-id>/`) — the exact directory `ralphctl start`/`resume`
bind-mount **read-only** as `/config` into the job container. Nothing that
runs inside that container — the worker's own shell, the API's config-CRUD
routes, the writable config overlay under `$HOME` — can write there; a `:ro`
bind mount is a kernel-enforced boundary at the mount-table level, and the job
container gets no elevated docker capabilities that could defeat it. So a
ruling's *authenticity* is a fact about where the file physically lives, never
about its wording or about a signature review would have to verify — the same property
`job.yaml`/`prd.md` already lean on for "the operator configured this, the run
didn't." See `src/ralphd/prompts/review.md`'s "Operator rulings" section for the rule review
is told to follow.

On-disk shape: `config_root(run_id)/amendments/NNN-<task-id>.md`, `NNN`
assigned monotonically by `ralphctl amend` itself (never supplied by the
caller), each file a small `task:`/`mode:`/`ts:` header (since v0.42 also
`tsEpoch:`, the same instant to the sub-second; `approach:`, `petition:` and
`clause:` lines where the ruling has them; a
[`principal:`](#principal) line when `RALPHD_PRINCIPAL` named who recorded it) followed by a blank
line and the ruling text verbatim (`engine.state.write_amendment`/
`amendment_entries`, the ONE reader/writer pair, mirroring the `steering/`
convention). `engine.loop`'s `_operator_amendment_review_context()` reads this
directory directly (never the writable overlay) at every point a review-phase
prompt is built, and appends every *criteria* ruling found
(`mode: waive`/`mode: replace`, and `mode: clause`/`mode: clause-waive`, which
name one clause and leave the others standing) as a mandatory, unconditional instruction —
review never has to (and must not) ask why the operator is entitled to grant
one. A `mode: as-written` ruling changes no criteria and is left out. So is a
`mode: status` ruling (v0.14, requirement E): it changes a task's `status` in `tasks.json`, applied by
the ENGINE at load time and at every later worker/review step boundary
(`LoopSupervisor._apply_operator_status_rulings` →
`engine.state.apply_amendment_status_rulings`, validated against the
task-status table, leaving `validationAttempts`, `tierLadderExhausted` and the
criteria text untouched and emitting an `amendment_status_applied` event with
`source: operator`), and it binds review's judgement of successCriteria not at
all — a status ruling is not a claim the criteria were met and must not be
able to read like one.

`--list` has no live half at all: `ralphctl amend --list` never talks to the
engine (unlike a ruling, which asks it for the task while it holds the record, and rings it once with `POST /reopen`, above), so there is nothing for a live container to answer differently than the file
on disk — it always reads `config_root(run_id)/amendments/` directly, live or
dead run, with a `(no operator rulings recorded)` notice when there are none.
Unknown run id is exit `3`; combining `--list` with a task id, text, `--file`,
`--waive` or `--status` is exit `2`, mirroring `steer --list`'s own mutual
exclusion. The table names a ruling's petition and clause ahead of its text, and
`--json` has them as `petition` and `clause` where the ruling has them.

### `ralphctl interrupt <run-id>`

v0.25 task 028b (PRD requirement K.3/K.4, #267): SIGINTs the current
iteration if one is running, without adding steering; if none is running
(the loop is idle between iterations, in a deferred wait, or in a backoff
wait) it wakes that idle wait instead, so an operator is never told the
request failed while the loop was simply idle. Exit `0` either way, with the
printed line naming which happened (`a running iteration was signalled` /
`an idle loop was woken (nothing was running to signal)`); exit `5` only for
a job that has already finished.

"A running iteration" above means any phase at all, `planning`/
`plan_review`/`review` included -- task 028c (PRD requirement K.6, #267)
names this explicitly because it is the one thing K does **not** touch: no
new interrupt semantics reach these three judging hats, and interrupting one
of them keeps exactly its pre-existing cost (`plan_review`'s own #161 policy:
one signal is re-asked in place for free, a second in a row over a fresh
plan spends a revision and re-ingests the plan) -- see docs/api.md's
`POST /interrupt` for the fuller statement.

### `ralphctl pause <run-id> [--note <text>]` / `ralphctl unpause <run-id>`

Hold/release the loop at the next iteration boundary. `paused` is the
operator's alone (v0.36 requirement A): `pause` records `state: paused`,
`pausedBy: operator` and the `--note` text (`pauseNote`) in `status.json` before
the loop waits, and `unpause` (it POSTs `/resume` to the live engine) clears all
three. The engine never pauses a run itself: its own stops are an
`awaiting_input` question, an `exhausted` hold or a failure. The hub shows an
**Unpause** button on a `paused` run, posting to the same route.

`unpause` releases a `paused` run and nothing else; on any other held run it is
refused (exit `5`) naming the command that does apply, before any HTTP call (an
exhausted run's engine has exited, so the CLI reads `status.json`):

- an `awaiting_input` run is **not unpaused**: it names `ralphctl answer
  <run-id>`, because a park is left by an answer. The escalation text and notification digest of
  the two findings parks name `ralphctl answer`, never `unpause`.
- an `exhausted` run is **not unpaused** either: it names `ralphctl resume
  <run-id> --iterations|--timeout|--approaches +N` for the budget that ran out.

A ruling never releases a run: `ralphctl rule <run-id> --file <ruling.md>
--name <slug>` records it and leaves the hold in place. The rulings that end a park by themselves are
those of `ralphctl amend`, when they let a run parked on a `petition_hold` or `dead_end` question
go on (v0.46 R3.4); they never release a findings or commit-secret park. Every escalation text the
engine produces names the live-run levers, never `ralphctl resume` -- `resume`
starts a fresh container over an existing run dir (crash recovery, budget
top-up) and is not for a run that is still alive.

A provider refusal ends the run `failed` with the refusal `ending`
(v0.36 F.5); a ruling has nothing to release. Fix the LLM profile or credentials
(`ralphctl llm`, `PUT /config/llm`), then `ralphctl resume <run-id>` re-runs the
refused work (a resume before the fix is refused again and ends `failed` again).

A judging hat with no verdict (v0.36 F.3) is an infra fault, not a park:
`verdict_gate: no verdict: output truncated` (or `review: ...`, `empty reply`,
or a review whose contract is unrepaired or whose findings channel is unusable),
once the first attempt and every `judge_retry_max` retry have failed, makes
the engine wait out the infra backoff under the unchanged outage budget
and ask the hat again as a fresh first attempt with a fresh retry allowance.
With `judge_retry_max: 0` the fault follows the first failed attempt. When the
outage budget (or the iteration budget or the deadline) is spent the run ends
`failed` with verdict `unreviewed`, review's verdict intact, never `rejected`;
`ralphctl resume <run-id>` continues it.

The rate-limit ceiling ends the run `failed` with the rate-limit-ceiling `ending`;
`ralphctl resume <run-id> --rate-limit-wait +N` raises the ceiling and
continues, and `ralphctl budget <run-id> --rate-limit-wait +N` raises it on a
live run.

With a notifier configured (`--notifier-url`), every operator-escalation pause
(review's and the peer gate's findings parks, the commit-secret park)
also POSTs the operator a bounded digest (at most `MAX_NOTIFY_CHARS`) instead
of the raw diagnostic text: run id, `pauseReason`, `approach n of m`,
blocking/residual counts, tasks reopened/inserted, spend this approach, the
hub URL when `hub_base_url` is configured, and the exact answer command(s)
for that reason, phrased the way the paragraph above describes, retried up to
3 times with 60/120 s backoff and recorded `notification.escalation_undelivered`
after the last failure. The `petition_hold` and `verified_unchanged` parks
(and the plan-phase gate's park) are not escalations: each sends ONE
best-effort notification, its own question text rather than a digest, in a
single POST with no retry; a failure is one `notification.failed` and leaves
the park in place. The digest covers every escalation reason, including the commit-secret park (`pauseReason:
commit_secret`, `state: awaiting_input`, raised from `worker`, which
continues at `worker`, not `review`): its digest names the offending
commit's `sha`, the `part` and the variable NAME, never the matched value,
reads `unavailable` for the findings and reopen/insert fields it has no
channel for, and its answer command names only `ralphctl answer <run>
--secret-handled`: a ruling never releases this park (v0.36 requirement D.1), even on an approach that
already carries a recorded rejection signature. pause. docs/api.md's `POST /pause` section lists the
full coverage.

There is no one-shot "proceed" for a bare unpause any more (v0.36 requirement
D.2): `status.json` no longer carries one, and the hub has no "resume without
a ruling" button: a park is answered with `ralphctl answer <run-id>`.

### `ralphctl retry <run-id>`

Wake a **degraded** run (one whose `status` shows `health: degraded` with a
populated `infraWait` — it is sitting out an LLM-endpoint outage) instead of
letting the escalating backoff run its course: posts `POST /retry`, which cuts
the current wait short and attempts the phase again immediately.

A manual retry also **resets the outage-budget episode clock**, so the wait
accumulated so far stops counting against `infra_outage_budget_s` (the attempt
number keeps escalating, so the *next* automatic backoff is unchanged). It
never unpauses a paused run and never touches steering — use `unpause` to
release an operator pause.

It also wakes a run waiting for a rate-limit window to reset (`status` shows
`waiting:   rate limit (...) until ...`): the same work re-runs at once. That
wait has no outage budget to reset.

Exit `0` woken · `5` the run is in neither wait (or already finished) ·
`3` unknown run · `4` API unreachable. `--json` prints the engine's
`{"retrying": true}`.

### `ralphctl undefer <run-id> <task-id>`

Release a **deferred** task now instead of waiting out its `deferredUntil` or
the tasks an `untilTasks` deferral waits behind (a worker's `verdict: "deferred"` report, or the engine's own re-poll
backoff). Posts `POST /tasks/<task-id>/undefer` through the same `api()` path
as `steer` and `retry`, and writes nothing host-side: the engine's loop
thread clears the deferral (`deferredUntil`, `deferredReason`, a condition's
`deferredCondition`) at its next selection boundary and emits `task.undeferred`
and `task.deferral_released` (`releasedBy: "operator"`), ending a deferred wait at once (its
`deferred_wait` event reads `boundedBy: "undefer"`). Prints
`undeferring task <id> (released at the loop's next selection)`.

Exit `0` accepted · `5` the engine's `409` (the job has finished, or the task
is not deferred), printed with the server's message · `3` unknown run · `4`
API unreachable (`API unreachable: …`). An unknown task id is the engine's
`404`, which exits `1`. `--json` prints the engine's
`{"undeferring": true, "taskId": ...}`.

The hub's **Undefer now** button does the same through
`POST /api/runs/<id>/tasks/<task>/undefer` (see the hub section below).

### `ralphctl budget <run-id> <+N|N>`

Change a **running** job's iteration budget in flight (`PATCH /config/budget`)
without restarting the container — the operator-facing answer to "the job is
about to run out of iterations and it is nearly there":

```console
$ ralphctl budget my-run +10      # top up: current budget + 10
$ ralphctl budget my-run 40       # absolute new budget
```

Same spec syntax as `resume --iterations`: `+N` is relative, a bare integer is
absolute — so a bare `-5` is an *absolute* -5 and is rejected, never read as a
decrement (lower a budget by passing the absolute value you want). The new
value is live at the next iteration boundary and immediately visible in
`status` (`iterationsBudget`) and `GET /config`; every accepted change emits a
`budget_changed` audit event.

This is a **live-engine** change to `/config/job.yaml` (read-only, so the
engine never rewrites it) but it now persists across a resume: a fresh
container's own startup seeds its budget from `max(status.json's
iterationsBudget, job.yaml's iterations)` (task 010, #51), so a plain
`resume <run-id>` with no flags already carries this top-up forward.
`resume <run-id> --iterations +N` is only needed to add *more* on top, and
it adds to that same effective (seeded) number, never to job.yaml's alone
(task 011).

Task 004 (#94 (c), operator-added scope) adds three more flags, each
independent and optional — any non-empty subset of the four (the bare
positional plus these three) reaches the engine in ONE request:

```console
$ ralphctl budget my-run --approaches +1        # top up the approaches budget
$ ralphctl budget my-run --timeout +3600        # push the job deadline out 1h
$ ralphctl budget my-run --iteration-timeout 900  # absolute per-iteration cap
$ ralphctl budget my-run +5 --approaches +1     # both in one request
```

`--approaches` maps to `maxApproaches` (refused with `5` if below the
current approach), `--timeout` to `jobDeadlineEpochS` (refused with `5` if
the resolved value is at or before now — `+N` extends the deadline by N
seconds, an absolute value is a Unix epoch second), `--iteration-timeout` to
`iterationTimeoutS` (seconds; applies to the *next* iteration, never one
already running). Same `+N|N` grammar as `--iterations` for every one of
them.

Task 010 (v0.27 requirement C.3) adds a fifth flag, `--cure-passes`, mapped
to `curePassCeiling` — the CURRENT approach's cure-round allowance, which
both cure channels (review's own and the peer verdict gate's) draw on
together; cure rounds are counted per approach (see
`curePasses`/`gateCurePasses`/`cureRoundTopUps` in [api.md](api.md)):

```console
$ ralphctl budget my-run --cure-passes +1       # add a cure round to the current approach
```

Refused with `5` if the resolved value is below the rounds the current
approach has already spent (its `curePasses` and `gateCurePasses` entries
combined). The top-up lands on the current approach only: a later approach
starts at `cure_pass_ceiling` again. Same `+N|N` grammar as every other knob.
Unlike the three knobs above, this one PERSISTS across a resume (it is
recorded on disk under `cureRoundTopUps`; see the table below).

`--rate-limit-wait` maps to `rateLimitMaxWaitS`, the ceiling in seconds on
the run's total rate-limit waiting (`rate_limit_max_wait_s`, default 86400).
A rate-limit wait that would pass it does not start: the run ends `failed`
with the rate-limit-ceiling `ending` (v0.36 F.4), and the notifier names the
window's reset. Raise the ceiling ahead of that on a live run:

```console
$ ralphctl budget my-run --rate-limit-wait +43200   # half a day more of waiting
```

The new ceiling is read before the next rate-limit wait. It persists across a
resume like `--cure-passes`. A run that already ended on the ceiling is not
live, so `budget` cannot reach it: use `ralphctl resume <run-id>
--rate-limit-wait +N`.

`--input-timeout` maps to `inputTimeoutMin`, the delay of a park's first
reminder in minutes (`0` = one every 24 hours; same `+N|N` grammar, and a bare
`0` is accepted). A first reminder that has not been sent moves with it. The CLI also writes the new value to the run's `job.yaml`
(`input_timeout_min`), so a resume keeps it:

```console
$ ralphctl budget my-run --input-timeout +30    # first reminder half an hour later
$ ralphctl budget my-run --input-timeout 0      # one reminder every 24 hours
```

`--spend HAT=…` and `--spend-approach HAT=…` change a spend cap (v0.39, #321;
see "Spend caps"). `HAT` is a hat name or `total`, or (v0.40, #325) a provider
name such as `aigw-openai` (`--spend <PROVIDER>=…` caps every hat whose model is
on that provider); the value takes three forms, at either level:

| value | meaning |
| --- | --- |
| `HAT=+USD` | top up: add USD to the cap the run has now (`review=+5`, `aigw-openai=+5`); refused with exit `2` when that hat or provider has no cap at that level |
| `HAT=USD` | set the cap absolutely (`review=40`); replaces an entry that came from the registry, a template or a `start` flag, whatever its source |
| `HAT=0` or `HAT=none` | remove the cap: the entry leaves that level of `job.yaml` entirely (the other level's entry is untouched) |

`--spend` is the overall cap, `--spend-approach` the cap on one approach, which
then applies to the current approach and every later one. Both are repeatable
and combine with every other `budget` lever in one call. A malformed spec, an
unknown hat name or a non-positive amount exits `2` with nothing changed, and a
cap that is set or topped up on a hat whose resolved model has no price in the
pricing chain is refused the way `start --spend-cap` refuses it (exit `2`, the
hat, its model and `no price in the pricing chain`, checked against the run's own
`job.yaml`); removing the cap of a hat, `total` or a provider in use is never
refused. A provider key is refused the same
way: a provider no model of the run's lineup is on exits `2`, whether the spec sets,
tops up or removes (`=0` / `=none`) its cap, naming it and the
providers in use, each followed by the hats whose models run on it
(`providers in use: aigw-openai (planning, worker, verify, ...)`), and a provider
with an unpriceable model on it exits `2` naming the provider, each hat and
model, for each spec that sets or tops it up even when a later spec of the same
call removes it again; nothing is written either way.

Each cap the call changes prints one line. A provider cap's line says
`(provider)` and names the layer each side came from, so overriding an entry
from the registry, a template or a `start` flag shows which one it replaced; a
hat's or `total`'s line is unchanged:

```console
$ ralphctl budget my-run --spend review=+5 --spend-approach worker=none
spend cap review: $20 -> $25
spend cap per approach worker: $5 -> none
$ ralphctl budget my-run --spend aigw-openai=+3 --spend-approach aigw-openai=none
spend cap aigw-openai (provider): $4 (registry) -> $7 (budget)
spend cap per approach aigw-openai (provider): $2 (flag) -> none
```

On a live run the new caps apply at the next boundary, like the other levers
(an iteration already running keeps the caps it was dispatched with). Every
entry the call touches is written to the run's `job.yaml` `spend_caps:` with
source `budget`, so it is still in force after a `resume`; removing the last cap
removes the `spend_caps:` key. A run with no live container (an `exhausted` run)
is changed in `job.yaml` alone.

**`resume` of a run `exhausted` by spend.** A plain `ralphctl resume <run-id>`
continues the run once a top-up has lifted every cap above its spend. While any
cap is still spent, `resume` exits `2` and names each such cap with its spend and
the command that would lift it:

```console
$ ralphctl resume my-run
resume refused -- exhausted: spend:review — 1 spend cap(s) still spent:
  overall cap on review: $20.40 spent of $20.00 (source flag); ralphctl budget my-run --spend review=+USD
raise or remove each, then ralphctl resume my-run
$ ralphctl budget my-run --spend review=+5 && ralphctl resume my-run
```

The capped hat is dispatched again by the resumed engine. The per-approach caps
are compared with the current approach's spend. A run `exhausted` with
`spend:<provider>` (or `spend:<provider>:approach`) is gated the same way: `resume`
names each provider cap still spent (`overall cap on the aigw-openai provider:
$1.80 spent of $1.50 ...; ralphctl budget my-run --spend aigw-openai=+USD`) and accepts once a
top-up or removal lifts every cap, after which that provider's hats are
dispatched again.

**Persistence across a resume — one row per knob (#94 (d); task 010, v0.27
requirement C.3 adds the cure-pass row):**

| knob | flag | job.yaml key | across a plain `resume` (no flag) |
| --- | --- | --- | --- |
| iterations | `--iterations`/bare positional | `iterations` | **live**: persists across a resume — task 010/#51's startup seeding carries the top-up forward automatically |
| approaches budget | `--approaches` | `max_approaches` | **reverts**: process-only while the container is live; a plain resume reverts to job.yaml's own value unless this resume itself passes `--approaches` |
| job deadline | `--timeout` | `job_timeout_s` | **reverts**: process-only while the container is live; a plain resume reverts to job.yaml's own value unless this resume itself passes `--timeout` |
| iteration timeout | `--iteration-timeout` | `iteration_timeout_s` | **reverts**: process-only while the container is live; a plain resume reverts to job.yaml's own value unless this resume itself passes `--iteration-timeout` |
| cure rounds (current approach) | `--cure-passes` | `cure_pass_ceiling` | **live**: persists across a resume — the top-up is recorded in status.json's `cureRoundTopUps` for the current approach and read back from disk |
| spend caps | `--spend`, `--spend-approach` | `spend_caps` | **live**: persists across a resume — the CLI writes the new caps to job.yaml with source `budget`, which a resume reads back |
| input timeout | `--input-timeout` | `input_timeout_min` | **live**: persists across a resume — the CLI writes the new value to job.yaml, which a resume reads back |
| rate-limit wait ceiling | `--rate-limit-wait` | `rate_limit_max_wait_s` | **live**: persists across a resume — the engine's own startup seeds it from `max(status.json's rateLimitMaxWaitS, job.yaml's rate_limit_max_wait_s)` |

`iterations` is seeded from the LIVE-set value on every resume because the
engine's own startup already reads
`max(status.json's iterationsBudget, job.yaml's iterations)` (task
010/#51); the cure-round top-up survives because it is read from status.json
(`cureRoundTopUps`). The
other three have no such seeding: they are read from
`cfg.max_approaches`/`cfg.job_timeout_s`
(indirectly, via `loop.deadline_epoch`, which `job_timeout_s` only seeds at
*startup*)/`cfg.iteration_timeout_s` — i.e. from job.yaml — every time a
container starts, live-set values included. A `budget --approaches +1` an
operator applied mid-run is gone the moment that container is replaced by a
plain `resume`; carrying it forward needs `resume --approaches +1` (or
whatever absolute value) on that same resume, which writes job.yaml's
`max_approaches` directly (see `ralphctl resume` below).

Exit `0` applied · `5` the engine refused (resulting budget below
`iterationsUsed`/the current approach/the cure passes already taken, a
deadline at or before now, or the job already finished — resume instead) ·
`1` the engine rejected a value (`422`) · `2` locally malformed spec, or no
knob given at all · `3` unknown run · `4` API unreachable. `--json` prints
the engine's `{"iterations": 40, "previous": 25, "iterationsUsed": 17}`
(plus `maxApproaches`/`iterationTimeoutS`/`jobDeadlineEpochS`/
`curePassCeiling`/`rateLimitMaxWaitS` and their `previous*` counterparts for
whichever of the other five were included).

### `ralphctl abort <run-id> [--reason <text>]`

Terminate the job (state `aborted`, honors on-complete mode).

One `abort` is enough for a run parked in `awaiting_input` (a dead-end,
petition-hold or review park) or held `paused`: the engine releases the park,
dispatches no further iteration, ends the run `aborted` and exits normally.
The park's own question is not carried out (no answer, no timeout outcome), and
`resume` stays available on the aborted run.

### `ralphctl stop <run-id>`

Shut down an **idle finished** container (calls `/shutdown`, then `docker rm`).
For a running job, refuses with exit `5` — use `abort` first, or `--force` to
abort+stop in one step. An `exhausted` run (the budget hold, v0.36
requirement G) is accepted with no `--force` and no `abort`, exactly as a
stopped run in a terminal state is: the hold means a budget ran out and the
iteration in flight already finished, so there is nothing live to interrupt.
Run dir is never deleted by `stop`.

The job container must pass the [owner check](#owner-check) (exit `5`
otherwise). For an id the registry does not hold, `stop` behaves the same if
the container passes, exits `5` if it does not and `3` if there is no
container; neither removes anything.

For a run without a usable [endpoint record](#reaching-a-runs-engine), `stop`
keeps all of these checks, sends neither the `abort` nor the `/shutdown` request,
and removes the container it inspected, by its id.

### `ralphctl rm <run-id> [--force]`

Delete a run's registry dir (history, artifacts, workspace-if-internal) and its
persisted config dir, and [reap the containers](#reap-check) still labeled `ralphd.run=<run-id>`
(under the run's recorded prefix).
Asks confirmation unless `--yes`. A job container under the run's name must
pass the [owner check](#owner-check) first (exit `5`, nothing removed).
For a run without a usable [endpoint record](#reaching-a-runs-engine),
`rm --force` and the hub's delete keep every check, send no request to the
engine, and remove the container they inspected, by its id.

It goes in the [order of a removal](#removal-order): the containers go before any
directory, and only once the run directory is gone does `rm` remove the run's
[callback registrations](#ralphctl-on-event-run-id---exec-cmd----remove-id) and its run file;
what they had not delivered is lost. The hub's delete does the same. A refused `rm`, or a run
directory that could not be removed, keeps them, and `stop`, `abort`, `pause` and `repair`
touch neither.

Deleting a run is one-way. When the registrations or the run file cannot be removed
afterwards, for example because the callbacks directory cannot be used, the run is deleted all
the same: `rm` exits `0` and the hub's delete answers as for any deletion. The file in the way
and the reason are said on stderr, the hub's log for the hub, and
[the callback process](#the-callback-process), started if it is not running, removes what is
left at a later look, once it can, and does not end before. `on-event --exec` for a run that is
deleted meanwhile registers nothing and exits `3`. If it cannot take out again what it had
stored, it says so in the same way and leaves that to the callback process too.

A `start` that uses the id of a deleted run again first removes what is still left of that
run's callbacks, with `--on-event` or without, so none of them is called for the new run. It
does so before it resolves or builds the job image. If it cannot, it exits `1` with no image
built and nothing created, says that they are left from a deleted run of that id and names the
path to remove. The run file is the last of them to go, so an id without
one has no callbacks. Without a run file, or when it cannot be looked at, `start` behaves as
without any callback, whatever else in the callbacks directory cannot be read or listed, up to
a directory without any access. While the id has a run file, a registration file that may be one
of the leftovers stops the `start` in the same way: one that cannot be read, or a damaged one
(one that lacks or garbles what `ralphctl` writes into a registration) or one of a newer `ralphctl`
that does not name another run id. Such a file is left as it is
and named in the callbacks log, and the run file stays as long as it does, also after `rm` or
`on-event --remove`. Once no such file is left, the next `on-event <run-id> --remove` removes the
run file, and for a deleted run the callback process does. Stated limit: a skipped or damaged registration that names the same run id
under another state directory, or no run id, keeps the run file as well, so a later `start` with
that id can be refused until the file it names is removed; this errs on the safe side and is not a
defect.

One limit: a callback of a deleted run can be called for a new run with the same id only if the
delete could not remove it, the background process has not removed it since, the callbacks
directory could not be looked at when the id was used again, and no first line of the old
record had been noted for it. In every other case the new record's first line shows that the
run is another one, and the old registration is removed; until the new record has that line,
nothing is called for it. The worst case is that what was left stays registered for the new run
and is called for its wake-ups until it is removed; the run itself is never touched.
`on-event <run-id>` lists what is registered and `on-event <run-id> --remove <id>` removes it.
A first line is noted in a registration made when the record had one, else with the first
successful call; the callback process also remembers the one it read, as long as it runs.

Plain `rm` requires the container to be gone: while a container record exists it
exits `5` with "container still exists — `stop` first (or `rm --force`)".

`--force` (task 029, #19) stops that container first and then deletes, so
disposing of a finished run is one command instead of `stop` + `rm`. It runs
exactly `stop`'s teardown (`/shutdown`, `docker rm -f` the job container, reap
the run's siblings, record the operator-termination marker and the host's
`operator-stop.json`), so the sibling and label discipline is the same one `stop`
uses.

`--force` is a shortcut past a **stale** container, not a way to kill live work:
it deletes only when the run's recorded state is terminal (`succeeded`,
`failed`, `aborted`) **or `finishing`** (task 014, #56) **or `exhausted`**
(v0.36 requirement G — the budget hold has no iteration in flight at all,
so it is accepted like a stopped run; plain `rm` gives it no refusal of its own
either, only the generic container-still-exists one). Anything else —
`starting`, `running`, `paused`, `awaiting_input` or an unrecognized state —
exits `5` with
"job still running (state: …) — `abort` first, then `rm --force`" and touches
nothing at all: no container is removed and neither directory is deleted.
Killing a live job stays explicit (`abort`, or `stop --force`).

`rm` asks docker about the job container through the same strict reading
`status` uses, and tells four states apart: **absent** (docker answered that no
such container exists — the only evidence of absence), **exited**, **running**,
and **unknown** (no docker client, an unreachable or refusing daemon, a
malformed answer). A run dir with **no `status.json`** is a run whose engine
died before writing one: with an exited container, `rm --force` removes the
container through `stop`'s teardown and then the run; with an absent container,
`rm --force` removes the run. A running container is refused (`5`) unless the recorded state is terminal
(`on_complete: idle` keeps a finished run's container up on purpose), an
unknown one always is,
as is a `status.json` that exists but cannot be read, decoded or parsed — a missing file
and a corrupt one are different things — and as is a container docker will not
remove (the run is then kept, with its state). A recorded state other than the
ones above, on a container that exists, is refused exactly as before.

The reflect unwind's `finishing` state (task 012, #56; a settled verdict not
yet written as a terminal state, sorted between `running` and `succeeded` in
the lifecycle order above) is neither of those cases: plain `rm`
refuses it too, but with its own wording naming the unwind —
"run is finishing (reflect unwind in progress) — wait for it to reach a
terminal state, or use `rm --force`" — checked before the generic
container-still-exists refusal, and regardless of whether a container record
exists (a crashed-mid-unwind run dir with no container left still gets the
accurate reason rather than silently becoming plain-`rm`-deletable).
`--force`'s terminal-state guard is deliberately widened to accept
`finishing` (and `exhausted`) once the container has stopped — while the
container is still running, a non-terminal run is refused with "job container
is still running (state: …)" and nothing is touched (E.2) — matching the hub's `ui_server.deletion_refusal` reasoning for the
same state (task 013): the verdict is already settled, so this is exactly the
case `--force` exists to let an operator past — it costs nothing extra beyond
what `--force` already costs for a terminal run (the container is stopped via
`stop`'s own teardown sequence before the directories are deleted).

A run with no container record is unaffected by `--force`: it takes the plain
path (siblings reaped, both directories deleted), so a zombie run dir still
recording `running` remains deletable as before. `--json` prints
`{"removed": "<run-id>", "stoppedContainer": true|false}`, with
`keptContainers` (`[{id, name}]`) when the [reap](#reap-check) left any for its
`<prefix>.reap=no`.

### `ralphctl on-event [<run-id>] [--exec CMD | --remove [ID]]`

Register a command that is called on this machine when a run needs attention or ends, list
what is registered, and remove it. What wakes it and what it reads on stdin is under
[Run callbacks](#run-callbacks-what-wakes-one-and-what-it-receives).

| form | effect |
|---|---|
| [`ralphctl start … --on-event CMD`](#ralphctl-start) | registers `CMD` for the new run, from the beginning of its record |
| `ralphctl on-event <run-id> --exec CMD` | registers `CMD` for an existing run |
| `ralphctl on-event [<run-id>]` | lists the registrations, of all state directories or of one run |
| `ralphctl on-event <run-id> --remove [ID]` | removes one registration of the run, or all of them |
| `ralphctl on-event install`, `uninstall` | sets the [callback process](#the-callback-process) up as [a service of your user](#on-event-install-and-uninstall), or takes that away |

`install` and `uninstall` are these verbs only when neither `--exec` nor `--remove` is given;
with one of them the word is a run id.

`CMD` is run by `/bin/sh`. **It is visible in the argument list of the `ralphctl` process,
and in the shell's history, when it is registered, so keep a secret in a file that the
command reads**, not in the command. No command prints a registered command or a part of
it. A usage error does not repeat the arguments of `on-event`, nor those of `start`, or of a
command line that names no command, when one of them begins with `--on-event` or an accepted
abbreviation of it. The first argument that is a command of `ralphctl` counts as the command,
and a usage error of any other command says what it refuses, whatever its arguments are.
Stated limit: a usage error of `start` can hide its arguments although no callback was meant,
when another option's value begins with `--on-event`, and the other way round, a command line
that names another command of `ralphctl` first is treated as that command's.

A registration's id is `cb-` plus 8 hexadecimal characters. Registering the same command
for the same run again changes nothing and gives the same id. After a removal, registering
gives a new one. Registering needs only the right to read the run directory, and returns at
once: it waits for neither the callback process nor a call. It records the
[variables a call gets](#how-the-command-is-run) as they are now.

**Where it starts.** At the end of the record's complete lines: what has happened is not
sent. A condition still in force is, and only that: the question a parked run is waiting
on, and the ending of the latest launch if it has one. This is decided once, when you
register, so an answer given before the first call takes nothing back. Register after
`resume` has returned: a first registration that races one can take the previous launch's
ending for the current one and then miss what follows.

**What a callback does not do.** It works only while this machine is on, and what was not
delivered before `rm` is lost. The engine's
[`on_complete_cmd`](architecture.md#completion-hook-prd-req-26) and its notifier are something else and
stay as they are. A call is a hint, not the source of truth: it can repeat, and it says
nothing a model or a job wrote. It cannot answer or change a run. There is no webhook and no
remote target. See also [the limits](#limits-of-a-callback).

The listing shows, per registration, its id, run, state directory, creation time, how many
events wait, `live` or `idle` (the latest launch has ended and all of it was delivered) and,
for a failing command, the failure. The first line says what the
[callback process](#the-callback-process) is: `running`; `restarted` when this command found
it down and started it; `down`, with the reason, when it could not; or `not needed` when
every listed registration is idle.

With `--json`:

| form | output |
|---|---|
| `--exec` | `{"id", "run", "stateDir", "created", "process"}`; `created` is false for a repeat |
| listing | `{"process", "callbacks": [{"id", "run", "stateDir", "state", "createdAt", "waiting", "failing"}]}`; `waiting` counts the undelivered events before folding, `failing` is null or `{"since", "tries", "last", "nextTryAt"}` |
| `--remove` | `{"removed": ["cb-…"]}` |

When `process` is `down`, an `error` field stands beside it.

| exit code | when |
|---|---|
| `0` | success, also when the process cannot be started: the registration stands and stderr says why |
| `1` | the registration cannot be stored or removed, or the callbacks directory cannot be read |
| `2` | a usage error, an unknown option included, an empty command or one longer than 8 KiB |
| `3` | an unknown run or registration id, or a run directory that cannot be read |

A run directory that cannot be read refuses all three forms for that run, so nothing is
registered or removed. The listing of all runs is still printed in full before it exits `3`,
and stderr names each run that cannot be read: its waiting events are not counted.

`ralphctl rm` and the hub's delete remove a run's registrations with the run.
Removing a registration does not stop a call under way. A run whose directory is gone but
that still has registrations can be listed and cleared.

### `ralphctl repair <run-id>`

Non-interactive diagnosis (task 008; PRD requirement E) for a run dir left in
an inconsistent shape by a crash outside the paths the engine's own
crash-consistency handling already covers. Validates `status.json`,
`tasks.json`, and `host.json` against their expected schemas
(docs/architecture.md's "State model" / "tasks.json schema (v1)") and
reports every issue found (malformed JSON, missing required fields,
unrecognized `state`/task `status` values, a `schemaVersion` newer than
this build knows, duplicate task ids) -- it never guesses at a fix on its
own; that's what the (separate, guarded) `--set-state`/`--env` flags are
for. It removes no container, and refuses (exit `5`) a run whose container
name another installation holds (the [owner check](#owner-check)). Of a run
whose [label prefix](#recorded-prefix) is not known it does not check the
container: the diagnosis lists the missing record, and `--set-state` and
`--env` exit `5`.

It also checks the **dangling-container condition** (task 021): a run whose
`status.json` records a non-terminal state (`starting`, `running`, `paused`,
`awaiting_input`, `finishing`, `exhausted`, or the state in which
0.35 left a run held at its deadline) while no container is running for
it -- either none exists at all, or one exists and has **exited** (issue #31: liveness has three states, and the exited one is
what an engine death leaves behind). This is the same check `doctor` reports
globally as `danglingRegistryEntries` (one implementation, shared), so the
two can never disagree; the *remedy* is shared too (task 025, one string in
one place), so both commands tell **one story** for the same run:

1. `ralphctl resume <run-id>` — continue it. Resume-first is the default
   advice because the container died but the run dir (plan, notes,
   artifacts, transcripts) is intact, so the work is still there to finish.
   Per-run auto-resume (`ralphctl doctor --fix`, on unless the run was
   started with `--no-auto-resume`) automates exactly this step.
2. `ralphctl repair <run-id> --set-state aborted` — declare it over,
   recording a `reason` naming the vanished container.

`repair` prints that remedy as part of the issue text, plus a `dangling`
field (`{runId, container, liveness}` or `null`) in `--json`, where
`liveness` is `"absent"` (no such container), `"exited"` (it is still
there, stopped) or `"unknown"` (docker could not be asked or did not answer) --
the issue text is worded per shape, since where to look for the cause differs even though the remedy does not.

- Refuses to touch a run whose container is currently running (a live
  engine already owns that run dir's on-disk state) -- exit `5`, nothing
  written, same as `resume`'s refusal. `--record-address` (below) is the
  exception: it is for a running job and does not touch the run dir.
- Every invocation but `--record-address` appends a `type: repair` audit line to the run's
  `events.jsonl` (`action`, what was `checked`, the issue count/
  list) -- never a secret value, since diagnosis only ever names files,
  fields, and task ids.
- `--json` prints `{"runId", "checked", "issues", "ok", "dangling"}`;
  `checked` is `["status.json", "tasks.json", "host.json", "container"]`.
  Plain output prints a readable one-issue-per-line summary. Exit `0` if no
  issues were found, `1` otherwise (mirrors `doctor`'s `ok`-based exit
  code).

No link in the run directory is followed: a link, or anything else that is not
a regular file, in place of `status.json`, `tasks.json` or `host.json` is
reported as unreadable, not as missing. `--set-state` reads nothing through a
link: it writes a new `status.json` in the link's place.

Exit codes: `3` unknown run, `5` container still running, or another
installation's container under the run's name, and `2` when `events.jsonl`
exists and is not a regular file (a symlink, say): the audit line would have
nowhere to go, so a diagnosis, `--set-state` and `--env` stop before they
change the state or the wiring. `--record-address` has
[its own](#record-address).

**`--set-state <state>`** (task 009) is a guarded escape hatch for a run
whose container died without the engine ever writing a terminal state to
`status.json`. It skips diagnosis and directly overwrites `status.json`'s
`state` field, after validating the requested value against the same
recognized-state list diagnosis checks (`starting`, `running`, `paused`,
`awaiting_input`, `finishing`, `exhausted`, `succeeded`, `failed`, `aborted`) and after the same refuse-while-running check. Every
other field in `status.json` is left untouched -- except that when the run
was in fact a zombie (the dangling-container condition above), a `reason`
is written alongside the new state naming the container and what happened to
it -- it no longer exists (died or was removed outside `ralphctl`), or it
exists and has exited without the engine recording a terminal state -- so the
terminal state on disk explains itself; for an already-terminal run no such
reason is invented.
`--json` prints `{"runId", "action": "set-state", "old", "new", "reason"}`
(`reason` is `null` when nothing vanished); the audit event
(`type: repair`, `action: "set-state"`) records the `old`/`new` state
values and the same `reason`. Exit `2` for an unrecognized state value (no
write, no audit event), `5` if the container is running.

**`--env KEY=VAL`** (task 010, repeatable) adds or updates a recorded
value in the persisted env wiring (`env-wiring.json` under the job's
config dir -- the mechanism from task 001/requirement A that lets
`resume` reproduce `--forward-env`/`--llm-env`/`--env` byte-for-byte).
This is the exact hand-edit the operator performed live before this
feature existed, done safely: an existing key is replaced in place
(preserving the file's key order), a new key is appended, the file stays
mode `0600`, and the value is never echoed to stdout/stderr or written
into the audit event -- only the `KEY` name is recorded. A subsequent
`resume` carries the updated value into the container exactly like any
other recorded env wiring. `--json` prints `{"runId", "action": "env",
"keys"}` (the list of key names touched, never values); the audit event
(`type: repair`, `action: "env"`) records the same `keys` list. Exit `2`
for a malformed `KEY=VAL` argument (no `=`; no write, no audit event),
`5` if the container is running.

<a id="record-address"></a>**`--record-address`** records where a running
job's API is, in the run's [endpoint record](#the-endpoint-record). Use it for a
job that has none: every job that was running when `ralphctl` was upgraded from a
version without the record, and a launch that warned that it could not write it.
It takes the run's launch lock without waiting and requires a running container
that passes the [owner check](#owner-check). The address is taken from that same
`docker inspect` answer: the published binding of the engine's port 7777, or, on
the host network, `RALPHD_BIND` and `RALPHD_PORT` of the container's configured
environment. It first makes `namespace.json` in the config directory hold the
container's full id, then writes `endpoint.json`. It neither reads nor writes the
run directory: it appends no audit line and needs no `events.jsonl`. It cannot be
combined with `--set-state` or `--env`. `--json` prints `{"runId", "action":
"record-address", "container", "apiUrl"}`.

| exit | when |
|------|------|
| `0` | the address is recorded |
| `2` | combined with `--set-state` or `--env`; the container is not running (`ralphctl resume <run-id>` writes the record); docker's answer holds no single usable address. Nothing is written |
| `2` | a write failed: the message names the file, and running the command again is safe |
| `3` | unknown run |
| `5` | another launch holds the run's launch lock, or the owner check refuses (also when docker does not answer). Nothing is written |

### `ralphctl artifacts <run-id> [ls|show <artifact>|pull <dest>]`

What the job left behind in the run dir's `artifacts/` — above all the `reflect`
phase's post-mortem and the prompt/skill diff it proposes (task 023, #18.3):

```
ralphctl artifacts <run-id>                # same as `ls`
ralphctl artifacts <run-id> ls             # the whole tree: size, name, path
ralphctl artifacts <run-id> show report    # one artifact: header block + body
ralphctl artifacts <run-id> pull ./out/    # copy the tree out (default: ./artifacts)
```

`show` takes a well-known name or any path under `artifacts/`:

| Name | Path | What it is |
|------|------|------------|
| `report` | `reflection/report.md` | the reflect phase's post-mortem report |
| `suggestions` | `reflection/suggestions.diff` | the prompt/skill diff the reflect phase proposes (applied only by `ralphctl suggestions <run> apply --yes`) |
| `reflect-failed` | `reflection/FAILED.md` | why the reflect phase left no report |
| `run-record` | `run-record.md` | the engine's own terminal record, human-rendered (task 006, B.1) |
| `run-record-json` | `run-record.json` | the JSON `run-record.md` renders from (task 006, B.1) |

`reflect-failed` is listed only while the file is on disk, and the engine
removes it the moment a reflect attempt succeeds (task 017, issue #43): a run
whose reflection failed, was resumed and reflected successfully the second time
lists `report` alone, and `show reflect-failed` exits non-zero — no stale
tombstone advertised beside a report that exists.

```
$ ralphctl artifacts brisk-otter-1408 ls
run:       brisk-otter-1408
      SIZE  NAME            PATH
     3,120  report          reflection/report.md
       844  suggestions     reflection/suggestions.diff
     1,905                  reports/pricing-anomaly.md
   142,338                  screenshots/hub/24-document-dialog.png

$ ralphctl artifacts brisk-otter-1408 show suggestions
run:       brisk-otter-1408
artifact:  reflection/suggestions.diff  (suggestions)
purpose:   the prompt/skill diff the reflect phase proposes (applied only by `ralphctl suggestions <run> apply --yes`)
size:      844 bytes
--- reflection/suggestions.diff ---
--- a/prompts/worker.md
+++ b/prompts/worker.md
@@
-...
+...
```

The same tree can also carry `run-record.md`/`run-record.json` once the run
reaches `finishing` (task 006, B.1) -- generic tree entries like the two above
until then, well-known ones (`run-record`/`run-record-json`) once written.

- **One resolver, one traversal guard.** `report`,
  `reflection/report.md` and `artifacts/reflection/report.md` are the same
  artifact (so every spelling the listing shows also works as an argument), and
  a name that is not addressing an artifact at all — empty, absolute, or
  containing `..` — is a usage error (`2`), decided once in
  `ralphd.engine.state.artifact_relpath` because the hub (task 024) puts that
  string in a URL.
- **No link is followed**, in any component of the path below the run directory.
  `ls` shows a link by name with `(link)` in the size column (`--json`: `kind`
  `link`, `exists` `false`, `bytes` `null`) and never its target; a linked
  directory is listed as one link and its content is not. `show` on a link, or
  on a path behind one, exits `1` as for a file that is not there and says it is
  a symbolic link. `pull` copies the regular files and directories, names each
  link it skips on stderr and exits `0`. When `artifacts/` itself is a link,
  `ls` shows that one link, named `artifacts`, `show` answers for every name as
  for a path behind a link, and `pull` names `artifacts` as skipped. A FIFO or
  device is left out. `pull` exits `1` when a file cannot be copied, for example
  when the destination is the run's own `artifacts/`.
- **A name is used as it is**: a backslash is a character of a file name like
  any other.
- **A binary artifact is described, never printed**: `show` on a screenshot
  prints `(binary file -- copy it out with ralphctl artifacts <run> pull)`
  instead of spraying the terminal. A file that exists but is blank prints
  `(empty)`; one that was never written exits `1` and names what *is* on disk —
  the `ralphctl docs` rule, same words.
- **Purely on-disk, no container needed and no snapshot notice**, like
  `ralphctl docs`/`iteration`: the agent writes these files into a directory the
  host holds, so a live run and one whose container is long gone read
  identically. `pull` works that way too.
- `--json` on the listing prints `{runId, artifacts: [...]}` with
  `path`/`key`/`title`/`file`/`available`/`exists`/`bytes`/`isText` and **no
  bodies** (a listing must not ship the artifacts themselves — the hub polls
  it); `--json show <artifact>` adds `body` and `text`, the complete rendering
  the human view prints; `--json pull` prints `{pulled}`.
- Exit codes: `0` · `1` the named artifact is not there, is a link, or a file
  could not be pulled · `2` not an artifact
  name (the message lists the well-known ones) · `3` run not found. Pinned by
  `tests/component/cli/test_cli_artifacts.py`.
- The listing and the header block are worded ONCE, by
  `ralphd.engine.state.format_artifact_listing` / `artifact_summary_lines` /
  `format_artifact_size`, so the hub's artifacts panel and dialog (task 024,
  `GET /api/runs/<id>/artifacts[/<path>]`) show the very same lines and the very
  same size cells — an artifact cannot be described as missing in one surface
  and empty in the other.

### `ralphctl router <run-id> [ls|show <index>]`

This run's own router calls (task 022, P, #80) -- the harness's per-state
fallback question, asked ONLY when a state's next legal edge is not decidable
from disk alone (`transitions.ROUTER_FALLBACK` is `{}` by design, so every
shipped run today answers with none):

```
ralphctl router <run-id>                  # same as `ls`
ralphctl router <run-id> ls                # every recorded decision: state, chosen edge, fallback used, attempts, model
ralphctl router <run-id> show 1            # one decision's full header block
```

- **Purely on-disk, like `ralphctl artifacts`**: `state.router_call_entries`
  reads `artifacts/router/decisions.jsonl`, the engine's own append-only write
  (`RunDir.record_router_decision`), so a live run and one whose container is
  long gone read identically.
- **Never a work iteration.** Every entry carries `chargesIteration: false`
  and the note `state.ROUTER_CALL_NOTE` says explicitly that a router call
  consumes no iteration and no approach and opens no `iterations/NNNN/`
  directory of its own -- `ls`/`show` print that same note, so nobody reading
  either surface mistakes a router decision for a worker attempt.
  `show`'s header also lists the candidate edges, the chosen target and
  guard, whether the declared fallback was used, attempts, model, and the
  same `tokensDisplay`/`costDisplay` vocabulary every other usage surface
  uses (`cost_bucket`).
- `--json ls` prints `{runId, routerCalls: [...]}`; `--json show <index>`
  prints `{runId, ...entry}`. Exit codes: `0` · `1` no router call at that
  index · `2` a non-numeric index · run-not-found per the shared `_require_run`
  gate.
- The listing and the header block are worded ONCE, by
  `ralphd.engine.state.format_router_calls_listing` / `router_call_summary_lines`,
  so the hub's router panel (`GET /api/runs/<id>/router`, below) and this verb
  show the very same lines -- a decision cannot be described one way on the CLI
  and another in the browser.

### `ralphctl suggestions <run-id> [show|apply] [--target DIR] [--only PATH] [--yes] [--ignore-conflicts]`

A finished run's reflect phase may leave `artifacts/reflection/suggestions.diff`:
a unified diff proposing edits to the loop's own material (`src/ralphd/prompts/`,
skills). Until v0.7 nothing could apply it — the reflect prompt forbids the
agent from doing so, and no host-side surface could either — so a wave's
self-improvement was an operator reading the diff and retyping it by hand. This
verb closes that loop **without ever writing something unseen** (task 041,
requirement P):

```
ralphctl suggestions <run-id>                    # same as `show`
ralphctl suggestions <run-id> show               # the diff + what it would touch; writes nothing
ralphctl suggestions <run-id> apply              # the same, then stops: nothing written (exit 2)
ralphctl suggestions <run-id> apply --yes        # the same, then writes, all-or-nothing
ralphctl suggestions <run-id> apply --yes --target ~/src/ralphd
ralphctl suggestions <run-id> apply --yes --only src/ralphd/prompts/worker.md   # take one file out of the diff
ralphctl suggestions <run-id> apply --yes --ignore-conflicts  # another run's diff also fits these files: this one wins
```

```
$ ralphctl suggestions brisk-otter-1408 apply --yes
run:       brisk-otter-1408
diff:      artifacts/reflection/suggestions.diff (13945 bytes)
target:    /home/you/src/ralphd
image:     5adb7924fa1b
--- the diff as proposed ---
--- a/src/ralphd/prompts/worker.md
+++ b/src/ralphd/prompts/worker.md
@@ -50,7 +50,13 @@
...
--- what it would touch ---
modify  src/ralphd/prompts/planning.md  (3 hunks)
modify  src/ralphd/prompts/worker.md  (3 hunks)
--- what was written ---
wrote   src/ralphd/prompts/planning.md
wrote   src/ralphd/prompts/worker.md
image:     5adb7924fa1b -> 63644df115a2  (the next `start` builds and runs it)
```

- **Nothing is written unseen.** Every invocation prints the diff and the exact
  list of files it would touch *before* anything is written — the write is the
  last thing that happens, after the plan the operator is looking at. `apply`
  with no `--yes` is therefore a dry run that ends in
  `nothing written -- re-run the same command with --yes to apply this plan`
  and exit `2`: an `apply` that wrote nothing is not reported as a success.
- **The target is a checkout, never a live run.** A job runs the prompts baked
  into its image, so applying a diff to the tree changes what the **next**
  `start` builds: the content hash of `container/`, `pyproject.toml` and
  `src/ralphd/` moves, and the human output shows it moving. The default target
  is the ralphd checkout this `ralphctl` runs out of; a wheel/`pipx` install has
  no checkout beside it, which is a usage error (`2`) naming `--target`, not a
  guess.
- **All-or-nothing, and a rejection names the hunk.** The matcher is
  `ralphd.cli.patch` (no `git`/`patch` subprocess, no fuzz, no renames): a diff
  whose context no longer matches is refused with one line per failing hunk —
  the file, its `@@` header and why (`no such context anywhere in the file`, `the
  change is already present in the file`, `the context appears N times, so its
  position is ambiguous`, a missing file) — exit `1`, and **not one byte** of
  even the hunks that did apply is written. `show` refuses the same way, so the
  check is scriptable with no write path involved.
- **Every path stays inside the target tree.** A diff in which the path of either
  header side (`---` or `+++`, after the `a/`/`b/` prefix is stripped) is
  absolute or has a `..` component is refused as a whole, its other files
  included: `show` and `apply` exit `1`, the message names the path, and nothing
  in the target is read or written. `/dev/null` keeps its meaning (the file is
  created or deleted). As another run's diff it counts as one that does not
  apply, so it is never a conflict. Links inside the target tree are yours and
  are followed as before.
- Re-running `apply --yes` on a diff that already landed is refused as `the
  change is already present in the file` rather than applied twice.
- **Never mid-flight** (requirement P part 2). An `apply` is refused, exit `1`,
  while a run that is *really running* is tied to the target tree — either its
  `host.json` `imageHash` says it is executing the image built from exactly this
  tree, or the tree is (contains, or sits inside) its mounted workspace. Both
  runs and reasons are named. The image tie is the one worth spelling out: the
  write cannot reach the live container, whose prompts are baked into its image —
  and that *is* the damage, because the checkout would silently stop describing
  the run you are watching. There is no override flag; apply to a copy
  (`--target DIR`) or wait for the run to finish, since a diff reaches a job only
  through the next `start` either way. A run recorded non-terminal whose
  container is gone does not block anything (that is `doctor`'s condition, and
  liveness is asked with the same three-valued docker question `resume` uses).
- **Two runs proposing edits to the same prompt are refused, not merged.** While
  another run's `suggestions.diff` *also still applies* to a file in this plan,
  `apply` exits `1` naming that run, its diff and the shared paths (`show` lists
  them under `--- other runs proposing edits to the same files ---`). Applying
  both would corrupt nothing — the matcher is context-exact — it would produce a
  third version of the prompt that neither run proposed, and nothing would say
  so. `--ignore-conflicts` is the explicit "this run's suggestions win"; the
  other diff is then re-planned against what was written and refused by the
  matcher rather than landing quietly on top. A sibling diff that no longer
  applies is not a conflict — it can never be written.
- **A subset is selected by file, up front** (requirement P part 3). A reflect
  diff is a batch of independent suggestions — v0.6's became eight issues, two of
  them wrong — so `--only PATH` (repeatable) takes just the files you name:

  ```
  $ ralphctl suggestions brisk-otter-1408 apply --yes --only src/ralphd/prompts/worker.md
  ...
  selected:  1 of 2 files (--only)
  --- what it would touch ---
  modify  src/ralphd/prompts/worker.md  (3 hunks)
  --- left out by --only ---
    skip  src/ralphd/prompts/planning.md  (3 hunks)
  ```

  The selection is made on the parsed diff **before the plan is built**, so
  everything downstream sees only what was selected: the plan that is printed is
  the plan that is written, still all-or-nothing, and the whole diff is still
  printed above it so nothing is hidden. What is left out is listed under `---
  left out by --only ---`, because a partial apply has to announce itself as one
  — including in `--json`, which grows `only` and `skipped` (and `paths` is then
  the selected subset). This is the opposite of writing the hunks that happened
  to apply: the tree that lands is one an operator named and was shown.
- **Hunks are not separately selectable**, and a `--only` path the diff does not
  touch is a usage error (`2`) listing the paths it does touch. A `@@` header is
  not a name you can select by — the same file's hunks renumber the moment one of
  them applies — while a path is exactly what the plan prints. To take part of
  one file: take the whole file and edit the rest back out, or apply to a scratch
  copy (`--target DIR`) and carry across what you wanted.
- Selection narrows the conflict check but never the live-run refusal: another
  run's diff that only touches a file you left out is no longer a conflict for
  *this* apply (nothing shared can be overwritten), while a run executing the
  target tree still refuses the write however few files you selected — the
  refusal is about the tree, not about which of its files move.
- **The hub does not surface this verb at all**, and that is deliberate CLI
  parity: the browser can read a run's `suggestions.diff` as an artifact
  (`GET /api/runs/<id>/artifacts/<path>`, read-only) and
  nothing more — there is no endpoint that plans, applies or selects, so the hub
  can only ever expose *less* than the CLI here. Writing the material the loop
  runs on stays an act at a terminal, with `--yes` typed by a person.
- **Almost purely on-disk**, like `ralphctl docs`/`artifacts`: the diff is a file
  in the run dir and the target is a directory on this host, so this verb never
  talks to a run's API and works identically for a run whose container is long
  gone. The one exception is the mid-flight refusal above: one `docker inspect`
  per run that is both recorded non-terminal and tied to this tree, and none at
  all otherwise.
- `--json` prints `{runId, diff, target, paths, applies, failures, imageHash,
  written, applied, only, skipped, liveRuns, conflicts}` (plus `imageHashBefore`
  after a write, and `reason` for the `apply`-without-`--yes` stop), so the plan
  — including both refusal conditions and any `--only` selection — can be
  inspected programmatically before an operator decides.
- Exit codes: `0` shown or applied · `1` no `suggestions.diff` in that run, an
  unreadable diff (the message names the offending line), a diff naming an
  absolute or `..` path (the message names the path), a diff that does not
  apply, a live run tied to the target tree, or an unresolved conflict with
  another run's diff · `2` `apply` without `--yes`, a `--target` that is not a
  directory, a `--only` path the diff does not touch, or no checkout to default
  to · `3` run not found. Pinned by
  `tests/unit/test_cli_suggestions_verb.py`,
  `tests/component/cli/test_cli_suggestions_guards.py` and
  `tests/component/cli/test_cli_suggestions_subset.py`.

### `ralphctl skills <run-id> [ls|get <name> <dest>|add <dir>|rm <name>]`

Inspect or hot-swap skills on a running job (API-backed; `add` tars and uploads,
`get` downloads one back). Changes take effect next iteration.

```
ralphctl skills <run-id> ls                 # name, origin (mounted/api), file count
ralphctl skills <run-id> get <name> <dest>  # write the skill dir to <dest>
ralphctl skills <run-id> add <dir>          # <dir> must contain SKILL.md; uploaded as <dir>'s basename
ralphctl skills <run-id> rm <name>
```

`add` validates locally that `<dir>/SKILL.md` exists before tarring/uploading
(exit `2` otherwise, naming the dir); the skill's name is `<dir>`'s basename.
`get` adds to a `<dest>` that exists and keeps its other files. It refuses the
whole archive (exit `1`, naming the member, nothing written) when a member's name
is absolute or has a `..` component, wherever it leads, or when a member, or what
a link member leads to, would not stay inside `<dest>`, also through a link that
is already there. The engine applies the same check to an upload.
`--json` on `ls` emits the raw `GET /config/skills` list. Exit `3` if `<run-id>`
has no run dir at all; exit `4` if the run exists but its container/API is
unreachable.

### `ralphctl skills install [--target DIR] [--force]`

The ONE `skills` action that takes no run id (task 022, requirement R, #88):
it installs `skills/ralphd/SKILL.md` -- this repo's own guide for a coding
agent driving `ralphctl` -- onto the local machine, so a coding agent's own
skills directory can pick it up. Everything above (`ls`/`get`/`add`/`rm`)
manages a *running job's* skill inventory over the API; this one never
touches a run at all.

```
ralphctl skills install                    # auto-detect the target, copy, verify
ralphctl skills install --target DIR       # install under DIR/ralphd instead
ralphctl skills install --force            # overwrite a locally-modified install
```

- **Target auto-detection**: without `--target`, checks (in this order)
  `~/.pi/agent/skills`, then `~/.claude/skills`; the first one that already
  exists as a directory wins, then the first whose *parent* agent config dir
  (`~/.pi/agent` or `~/.claude`) exists even without a `skills/` subdirectory
  yet, and only when neither agent has ever been set up on this machine does
  it default to creating `~/.pi/agent/skills`. `--target DIR` names the
  parent directory directly (the skill lands at `DIR/ralphd`), overriding
  auto-detection entirely.
- **Copy, not symlink**, so it works the same whether this install is a
  checkout or (once packaged) a wheel, and so a later `install` can tell
  *unchanged, upgrade it* from *the operator edited it*.
- **Version stamp**: every placed copy gets a `.ralphd-skill-stamp.json`
  recording this build's `__version__` and a content hash of what was placed.
  A later `install` recomputes the target's current hash (stamp file
  excluded) and compares it to the recorded one: unchanged means "safe to
  overwrite with the current source" (this is also how an upgrade lands
  without `--force` -- only the *source* changed, not the target) --
  changed means a local edit, refused with exit `2` naming the target and
  `--force`, unless `--force` is given.
- **Verifies, rather than trusting the copy returned**: after placing, it
  re-checks the agent's own discoverability rule -- a directory containing
  `SKILL.md` -- and reports exactly that (`--json`: `{"target": ..., "verified":
  true}`; human: "installed '...' to ... -- verified discoverable (directory
  contains SKILL.md)"). A placement that somehow didn't leave a discoverable
  `SKILL.md` behind exits `1` rather than reporting success.
- **Wheel installs** (task 023): `skills/` is shipped as package data the same
  way `container/` etc. already are (`pyproject.toml`'s `force-include`,
  `cli/image.py: image.packaged_skill_dir`), so a real `pipx install ralphd`
  now has a real source instead of the checkout-only refusal task 022
  shipped: a checkout's `skills/ralphd` wins when there is one,
  `<installed ralphd>/_image/skills/ralphd` otherwise, and exit `2` only if
  somehow neither exists.
- **`ralphctl doctor`** reports whether this operator skill is installed at
  all (task 023): an `operator skill: installed` / `missing` / `stale (built
  from <old version>)` line, driven by the same install stamp -- `stale`
  means the discoverable copy's stamped version differs from this
  `ralphctl`'s own; report-only, like the job-image staleness line, so it
  never flips the overall verdict.

### `ralphctl creds <run-id> [ls|get <name>|add <file>.env|rm <name>] [--kind env|vars]`

Runtime credential management (API-backed, env-file convention).

```
ralphctl creds <run-id> ls                # name, size, mtime -- never values
ralphctl creds <run-id> get <name>        # prints the file contents to stdout
ralphctl creds <run-id> add <file>.env    # uploads/replaces; name is <file>'s stem
ralphctl creds <run-id> rm <name>
ralphctl creds <run-id> add <file>.vars   # a non-secret .vars entry (see --kind)
ralphctl creds <run-id> rm <name> --kind vars
```

`--kind env|vars` (every action; default `env`) selects the credential kind
(the API's `kind` field, see `docs/api.md`): `env` is a secret file, `vars` a
non-secret `<name>.vars` file whose values are never scrubbed. `add` takes the
kind from the file's suffix when `--kind` is not given; a `--kind` that
contradicts the suffix exits `2` (`--kind vars` with `ci.env`). `rm`, `get` and
`ls` need `--kind vars` to act on a `.vars` entry, and `--json` on `add`/`rm`
reports the `kind`. `ci.env` and `ci.vars` are independent entries.

`add` requires a `*.env` or `*.vars` file (exit `2` otherwise, naming the file); the
credential's name is the file's stem (`github.env` -> `github`), and it lands
at `~/.creds/<name>.<kind>` (mode 0600) in the container immediately, no restart
needed. `get` prints the file (read-back is by design — the API token *is*
the cred boundary); `rm` deletes. `--json` on `ls` emits the raw
`GET /config/creds` list (never a `value` field). Exit `3` if `<run-id>` has
no run dir at all; exit `4` if the run exists but its container/API is
unreachable. The agent sees the updated inventory at the next iteration.

### `ralphctl prompts <run-id> [ls|set <phase> <file>]`

Inspect or hot-swap phase prompts.

```
ralphctl prompts <run-id> ls                    # name, effective source: builtin/mounted/api
ralphctl prompts <run-id> set <phase> <file>    # override <phase>'s prompt, effective next iteration
```

`<phase>` must be one of `planning`, `worker`, `review`, `task-verify` (exit
`2` otherwise, naming the valid set, checked locally before any HTTP call);
`<file>` must exist and be non-empty (exit `2` otherwise). `set` uploads the
file's raw text to `PUT /config/prompts/{phase}`, which takes effect the next
time that phase's prompt is built (never retroactive to an in-flight
iteration). `ls` reflects the new source as `api` immediately after `set`.
`--json` on `ls` emits the raw `GET /config/prompts` list. Exit `3` if
`<run-id>` has no run dir at all; exit `4` if the run exists but its
container/API is unreachable.

There is no start-time `--prompt-override` flag: a prompt is either overridden
live with `set` (the run's own config dir is a read-only mount, written by
`start`) or replaced in the source tree of the image being built.

### `ralphctl llm`

LLM profile inspection:

```
ralphctl llm profiles                 # list profiles (~/.ralphd/llm-profiles)
ralphctl llm show <profile>           # resolved (redacted) view
ralphctl llm test <profile>           # ping each (harness, model) pair through the runner
ralphctl llm test <profile> --harness codex   # ping the profile's model on the codex harness
```

Mid-run rotation of a live job's endpoint/key is an **API-only** capability in
v0.6 (`PUT /config/llm`, docs/api.md): there is no `ralphctl llm set` wrapper
yet.

`profiles` lists the two built-ins (`host`, `none`, tagged `(builtin)`) followed
by every `<name>.yaml` under `<registry>/llm-profiles/`, in that order.
`--json` emits `[{"name": ..., "builtin": true|false}, ...]`.

`show <profile>` fully resolves the profile (same resolution `start --llm
<profile>` performs) and prints it with every `env:` value replaced by
`***REDACTED***` and every `pi:` field that came from a
`${env:}`/`${file:}`/`${cmd:}` reference likewise masked -- literal `pi:`
fields (e.g. `baseUrl`) stay visible so the resolved shape is still useful
for diagnosis. `model`/`fast_model`/`price_strategy` are printed as declared
(`(unset)` when the profile has no opinion), and the line after
`price_strategy` is `billing: <payer> (<basis>)` (#298) -- the profile's
`billing:` block with its fallbacks applied, e.g. `billing: AIGW gateway
(chargeback)`; billing values are literal, never masked. `host`/`none` have no file to
resolve; `show` reports them as
built-in with nothing to redact. Exit `3` for an unknown profile name (no such
`<name>.yaml`); a profile that fails to *resolve* (unset `${env:}` var,
unreadable `${file:}`, failing `${cmd:}`) exits `1` with the same diagnostic
`start` would show. `--json` emits the full resolved (redacted) document.

`test <profile>` first resolves the profile on the host exactly like `start`
(same exit codes: `3` unknown name, `1` unresolvable reference, unredacted
since nothing is printed) -- no docker needed for this part. It resolves the
env, mounts, `pi:` fragment and headers, `harness:` and `builtin_providers:`
and the provider declarations (`wire`, `base_url_env`, `token_env`: staged as
`llm-wiring.json` beside the pi config, so the ping routes as a run does; the
route check, plain or with `--hats`, applies them);
for `host` it stages the host's `~/.pi/agent` files with `!command` apiKeys
resolved, as `start --llm host` does. If resolution succeeds and a docker
daemon answers `docker version`, it pings every distinct (harness, model)
pair the run would use, each through the runner an iteration uses, in a
throwaway container from the run image, as the agent uid:

```
docker run --rm -i --user 1000 --label <prefix>.llm-test=<name> <resolved env/mounts> [-v <staging>:/config:ro] <image> --llm-ping --harness <h> [--model <m>]
```

The command goes through the image's entrypoint, which forwards its arguments to the engine.
The pi config is staged in a host directory mounted at `/config`, as a run's is, and the
entrypoint copies it into an agent-owned, writable `~/.pi/agent`, so pi can write `auth.json`.

Each pair is judged by its `IterationResult`, not the container's exit
status, so an in-band provider error fails it. The output is one line per
pair:

```
ok  pi  acme/m1
FAIL claude-code anthropic/claude-sonnet-5  refused: 400 invalid_request: ...
ok  codex  aigw-openai/openai.gpt-5.6-sol
```

A `codex` pair builds the same `CodexRunner` an iteration uses, so a ping
without `AIGW_OPENAI_BASE_URL` or `AWS_BEARER_TOKEN_BEDROCK` (or the provider's declared
variable) fails as `refused:
codex_gateway_not_configured: ...`, a Codex CLI below `CODEX_MIN_VERSION` as
`codex_version_too_old`, and a missing one as `codex_cli_not_found`.

The failure line carries the fault class (`refused`, `rate_limit`, `infra`,
...; `no-verdict` when the container printed none) and the scrubbed provider
message. When the runner exits non-zero without an error of its own, the
message is `the runner exited N: <tail>`: the tail is the last of the child's
stderr (the ping transcript's non-JSON lines and the claude-code wrapper's
`stderr.log`), whitespace collapsed, scrubbed of every known secret value and
kept to its last 300 characters. A `getaddrinfo ENOTFOUND` exit stays `infra`
and now names the resolver error in the line. A `claude-code` provider `404` whose
error is `model_not_found` is `refused`, as `not_found_error` is; a pi gateway
`404 model_not_found` stays `infra`, as in a run. `--json` prints a list with one verdict per pair (`profile`,
`image`, `harness`, `model`, `ok`, `faultClass`, `reason`, `message`,
`exitCode`). The exit status is `1` if any pair fails, else `0`.

| Option | Default | Meaning |
|--------|---------|---------|
| `--image <ref>` | the run image | image to ping in; by default the one `start` would run (template, registry, `RALPHD_IMAGE`, else the content-hashed image, built on a cache miss) |
| `--model <ref>` | the profile's `model` | model to ping; with `--hats`, the job's base `model` |
| `--harness <name>` | the profile's `harness:` | ping the one pair on this harness (`pi`, `claude-code` or `codex`) instead of the profile's own, e.g. `--harness codex` to ping an OpenAI-gateway profile's model through the codex runner. Exits `2` with `--hats`; there use `--harness-for HAT=NAME` |
| `--hats` | off | ping every hat's (harness, model) pair and every configured `model_tiers` leaf, merged as `start` merges them: registry `config.yaml` < `--template` < the flags below |
| `--template <name>` | none | the template whose `job.yaml` `model:`/`models:`/`model_tiers:`/`harnesses:` (and image keys) `start --template` would use |
| `--network <net>` | `--template` `job.yaml` `network:`, else the registry's `network`, else none | docker network for the ping container, resolved as `start` resolves it; every ping, including each `--hats` ping, gets `--network <net>`. None means no `--network` argument (the default bridge). Pass `host` for a gateway that resolves only on the host (a tailnet or VPN name) |
| `--model-for HAT=REF` | none | as on `start`; repeatable; needs `--hats` |
| `--model-for-tier HAT:TIER=REF` | none | as on `start`; repeatable; needs `--hats` |
| `--harness-for HAT=NAME` | none | as on `start`; repeatable; needs `--hats` |
| `--no-ping` | off | resolve only; skip the container ping even when docker answers |

Before the ping and with or without `--no-ping`, every pair goes through the
route check `start` runs before iteration 1: with `--hats` the merged job,
without it the one pair (the profile's model on its harness, or on
`--harness`). A `claude-code` hat whose model or tier reference is neither
`anthropic/*` nor a key of the profile's `anthropic_compatible` `models` (E.6)
is refused with `start`'s message and exit `1`, and no container runs (`hat
'planning' runs on the claude-code harness but is configured with model 'X',
whose provider 'Y' is not 'anthropic'; ...`; without `--hats` the message
begins `the model runs on ...`). A reference the block maps passes whatever its
provider is spelled like, but only when the profile env sets both of the
block's `base_url_env` and `token_env` variables; an unset one is refused the
same way (`... which the profile's anthropic_compatible block routes to its
endpoint, and X is not set; it does not fall back to the subscription
(claude_code_endpoint_not_configured)`). A `codex` hat whose reference is not
an OpenAI-family route (the provider's declared `wire`, else `openai` in the
ref) is refused the same way (`... the codex harness only serves OpenAI-family
models`). A `codex` hat whose provider declares `base_url_env` or `token_env`
is refused when the profile env does not set that variable, as a run's start
refuses it (`... declares the variable X, and X is not set; ...`). Only those
rules apply: the pi provider-key rule reads the staged
`~/.pi/agent/models.json`, which `llm test` stages only when it pings.

When docker isn't reachable (or `--no-ping` is given), the ping is skipped
and resolution success alone is reported (exit `0`).

### `ralphctl resume <run-id> [--iterations +N] [--rate-limit-wait +N]`

`--rate-limit-wait +N|N` (v0.36 F.4) raises the rate-limit wait ceiling in
seconds (job.yaml `rate_limit_max_wait_s`), the way to continue a run that ended
`failed` with the rate-limit-ceiling `ending`; the engine seeds its ceiling from the
larger of that and the run's recorded `rateLimitMaxWaitS`, and counts
rate-limit waiting from zero again. A run that ended `failed` with the refusal
`ending` resumes after the LLM profile or credentials are fixed
(`PUT /config/llm`); one that ended `failed` on a judge fault resumes at the
point the engine computes for it.

Once the new container runs, `resume` ends an earlier `abort` or `stop`: it
removes the host's record `operator-stop.json` and the run directory's
`operator-termination.json` (see
[`doctor --fix`](#ralphctl-doctor---fix-self-recovery-sweep)). A `resume` that
fails keeps both. A file that cannot be removed is a warning that names it; while
a record or an operator's marker stays, automatic resume stays off for this run.

Start a fresh container against an existing run dir (PRD req 16). The engine
detects pre-existing `tasks.json`/completed iterations on startup and
continues the job instead of re-planning; `resume` just has to reproduce
`start`'s docker-run wiring for the *same* mounts:

- `<run-dir>` and `<config-dir>` (creds/skills/pi config already staged
  there from the original `start` survive as-is — nothing to re-derive).
- The workspace(s), if the original `start` used `--workspace` (the host
  path(s) are recorded in the run's [launch record](#the-launch-record) — as
  `workspace` for a single unnamed mount, `workspaces` (name→path) for the
  multi-repo case — and reused verbatim; the positional resume command never
  needs `--workspace` itself, and refuses it. A run without an intact record
  needs [the explicit choice](#resume-without-a-record)).
- The recorded `.api-token`, if any (`-e RALPHD_API_TOKEN=...`), so the
  same client-side token keeps working against the new container. Read from
  `<control-creds-dir>` (task 003, requirement A, #201 -- host-only, never
  bind-mounted into any container). Only a run without an [intact launch
  record](#the-launch-record), which a pre-task-003 build may have started,
  has its `<run-dir>/.api-token` and `.control-token` moved there, by its
  first resume. The job can write the run directory, so only a regular file of
  at most 4 KiB is read, never through a symlink; anything else under either
  token name is deleted without being read. A file that was read and is not UTF-8 text is deleted
  and not moved.
- **The recorded `.control-token` (task 004, #62 candidate 1, requirement
  A), unconditionally** -- unlike `.api-token`, this one exists on every
  run `start` created after task 004 landed, whether or not `--api-token`
  was ever passed, because it is what gates the mutating half of the API
  (`/abort`, `/pause`, `/resume`, `/retry`, `/shutdown`,
  `PATCH /config/budget`, every `PUT`/`DELETE` under `/config`) closed to
  an iteration by default -- see `docs/api.md`'s "container boundary"
  section. Read from the same `<control-creds-dir>` as `.api-token`
  (task 003). A run started before task 004 (no `.control-token` anywhere)
  resumes exactly as it did before: the mutating gate stays open, the same
  as `.api-token`'s own absent-file behaviour, never retrofitted.
- The `--llm` wiring resolved at `start` time (task 058, operator steering
  018): whichever env vars and extra mounts `start` added on top of the
  base wiring above — `--llm host`'s forwarded `HOST_LLM_ENV` vars
  (`ANTHROPIC_API_KEY`, `AWS_ACCESS_KEY_ID`, ...) and its `~/.aws` mount if
  present, or a named profile's fully-resolved `env:`/`mounts:` (including
  anything that came from a `${env:}`/`${file:}`/`${cmd:}` reference) --
  are persisted at `start` time to `<config-dir>/llm-wiring.json` (mode
  `0600`, never under the run dir proper, never returned by any HTTP
  route -- the same at-rest pattern already used for
  `<config-dir>/pi/models.json` and `<control-creds-dir>/.api-token`) and
  reproduced byte-for-byte by `resume`,
  regardless of what the operator's *current* shell has (or lacks) at
  resume time. A run started before this existed (no `llm-wiring.json` on
  disk) resumes exactly as it did before — no error, just nothing extra to
  reproduce.
- The resolved `--llm-header` pairs (task 045, #177): since `resume` never
  recreates `<config-dir>/pi/models.json`, a header merged in at `start`
  reproduces for free just by the config dir surviving — nothing extra to
  do with no flag. `resume --llm-header NAME:VALUE` (repeatable, same
  spec shape as `start`'s own flag, `${env:}`/`${file:}`/`${cmd:}` resolved
  on THIS resuming host) OVERRIDES: it merges over whichever headers were
  persisted (a same-named header wins, any other persisted header is
  kept), re-merges the result into `pi/models.json`, and re-persists the
  new effective map to `llm-wiring.json`'s `headers` field — so a LATER
  resume with no flag replays the overridden value, not the original
  `start`'s.
- The resolved `--forward-env`/`--llm-env`/`--env` pairs from `start` time
  (task 001): these three generic, non-`--llm`-derived flags are resolved
  once at `start` and persisted, in the exact order applied, to
  `<config-dir>/env-wiring.json` (mode `0600`, same at-rest pattern as
  `llm-wiring.json`) — so a job whose LLM credentials arrived via e.g.
  `--forward-env 'AWS_*'` resumes with those *original* values, never
  re-read from the resuming shell's own (possibly absent or different)
  environment. `resume` replays `llm-wiring.json`'s env/mounts first, then
  `env-wiring.json`'s pairs, matching `start`'s own precedence (a later
  duplicate name wins). A run started before this existed (no
  `env-wiring.json`) resumes exactly as before — no error, no extra `-e`
  flags. `resume` has no override flags of its own for these yet; only the
  recorded values are replayed.

**An `exhausted` run needs a top-up of the budget it names (v0.36 requirement
G).** When a run spends its iteration budget, its job deadline or its approach
budget it holds in the non-terminal `exhausted` state (`verdict: null`,
`exhaustedBudget` = `iterations`, `time` or `approaches`; a spent spend cap holds
with `spend:<hat>`, `spend:<provider>`, `spend:total`, `spend:<hat>:approach` or `spend:<provider>:approach` instead, v0.39 #321,
and `resume` refuses that hold, naming each cap still spent with its spend,
until `ralphctl budget <run> --spend` or `--spend-approach` lifts it). `resume` refuses it
without a top-up of that budget, exits `2` and prints the budget and the exact
command:

```console
$ ralphctl resume my-run
ralphctl: resume refused -- exhausted: approaches 3/3 — ralphctl resume my-run --approaches +1
```

The named flag is `--iterations` for `iterations`, `--timeout` for `time` and
`--approaches` for `approaches`. Any other top-up passed alongside is still
applied to `job.yaml`, so after `resume my-run --iterations +5` on an
approaches hold the next resume needs only `--approaches +1`. With the top-up
the run continues where it held: at the step it held at for `iterations` and
`time`, at the replan on the next approach number for `approaches`. A run directory written by 0.35 that held at its deadline reads as `exhausted` (the budget is taken from its recorded reason) and resumes the same way.

`--iterations +10` adds 10 to the *effective* budget -- `max(status.json's
iterationsBudget, job.yaml's iterations)`, the same number the engine's own
startup seeding (task 010, #51) would pick -- before the container starts (a
bare integer, e.g. `--iterations 30`, sets it absolutely instead); omit it to
just continue with whatever budget remains (a plain resume already carries a
live `ralphctl budget` top-up forward without this flag).

Task 004 (#94 (c)+(d), operator-added scope) adds three more `+N|N` flags,
each independent and optional, written straight into job.yaml *before* the
container starts, right next to `--iterations`'s write above:

```console
$ ralphctl resume my-run --approaches +1            # job.yaml max_approaches += 1
$ ralphctl resume my-run --timeout +3600            # job.yaml job_timeout_s += 3600
$ ralphctl resume my-run --iteration-timeout 900    # job.yaml iteration_timeout_s = 900
```

A run that an engine before v0.46 ended `failed` with
`ending: unschedulable_task_graph` resumes with a plain `ralphctl resume <run>`:
the engine re-enters the approach where `_resume_point` computes it and clears
`ending`, and a graph that still faults parks (`no_selectable`). The no-progress guard
parks the run on a [`dead_end` question](#a-dead-end-question) too (`ralphctl answer`, a `ralphctl amend` ruling on an open task, or `ralphctl abort`), with approaches left or not; a plan finished but for
unsettled petitions goes to final review for a ruling instead (v0.42 B.1). A run that an
older engine held `exhausted` on `approaches` continues with the `--approaches +N` form above.

`--approaches` writes `max_approaches`, `--timeout` writes `job_timeout_s`,
`--iteration-timeout` writes `iteration_timeout_s` -- the base a `+N` tops
up is job.yaml's OWN current value for that key (never a live-engine
value: unlike `iterations`, there is no status.json seeding for these
three, by design -- see the budget table below).

**None of the three persists from a live container the way `iterations`
does (#94 (d)):** a live `ralphctl budget --approaches`/`--timeout`/
`--iteration-timeout` change only ever lives in that container's own
process (`PATCH /config/budget`'s `maxApproaches`/`iterationTimeoutS`/
`jobDeadlineEpochS` are process-only, never seeded from status.json), so a
PLAIN `resume` with none of these three flags REVERTS every one of them to
whatever job.yaml already said -- this run's `start`-time value, or an
earlier `resume --approaches`/`--timeout`/`--iteration-timeout` that itself
passed a flag. Carrying a live change forward needs passing the same flag
(with whatever value you want to keep) on the resume that follows it. See
`ralphctl budget`'s section above for the full per-knob table.

**Docker access (#297).** With neither flag, `resume` re-applies the docker
access recorded for the run in `<registry>/configs/<run>/docker-access.json`
(written by `start`, and by any resume that passed a flag): the socket is
re-validated, the ROOT-EQUIVALENT warning is printed again, and a one-line
`docker access: on (recorded at start; ...)` notice says where it came from.
Precedence is explicit flag > record > off:

| flag | effect | recorded |
|---|---|---|
| (none) | the recorded value; **off** for a run with no record (one started before 0.32.2) | no |
| `--allow-docker` | mount the socket | yes, `setBy: resume` |
| `--no-allow-docker` | no socket, no `RALPHD_HOST_*` env | yes, so later bare resumes keep it dropped |

The two flags are mutually exclusive (exit `2`). When the record says on but
the socket is missing or not a socket, `resume` **refuses** with exit `2`
before it changes anything (no container removed, no `job.yaml` top-up
written) and names the record and `--no-allow-docker` — it never silently
drops the socket. A record that exists but cannot be read (truncated, not
JSON) is refused the same way, naming the file: it may have been a grant, so
it is never read as off — pass `--allow-docker` or `--no-allow-docker` to
decide, and that flag rewrites the record. A `doctor --fix` auto-resume replays the record the same way
and reports such a refusal as a [refused run](#refused-and-busy), with its reason in `autoResume.failed[].error`. The record
lives in the config dir, never in the run dir's `host.json`: the run dir is
writable from inside the container, so the agent cannot grant itself the
socket for its next resume.

With docker access on, `resume` passes the job container what `start` passes
(`SPEC.md` §13.2 lists it), and refuses with exit `2`, before it changes
anything, an image without the label `ralphd.docker-proxy=1` under a label
prefix other than `ralphd`, under a `docker_reap` other than `caller`, or while a
container of the run labelled `<prefix>.reap=no` exists. Elsewhere such an image
gets the socket as it is, with a warning that labels are not enforced. Pass
`--image` with an image built by this version, or `--no-allow-docker`. The image
checked is the one the resume runs; a `base_image` derivative that is not built
yet counts as one with the proxy and is not pulled. An image that cannot be
pulled or inspected for this check, or whose labels docker does not answer
readably, also exits `2`, before anything changes. So does a failed inspection
of the recorded image, unless the client says that it has no such image, an answer
for its id that is not an image id (`sha256:` and 64 hexadecimal digits, or the
digits alone, as Podman answers), and a
`base_image` derivative that this install has no source to build. "No such
image" is docker's sentence (`No such image: <ref>` or `No such object: <ref>`,
with or without `Error: ` or `Error response from daemon: ` before it) or
podman's `Error: <ref>: image not known`; lines that begin with `WARNING`,
`time=… level=warning …` lines and podman-docker's "Emulate Docker CLI using
podman" notice are ignored beside it, and any other line leaves the question
open, which is the failed inspection above.

If the old container cannot be removed, `resume` exits `1` and starts nothing;
the docker access record and the launch record stay as they were.

**`docker_reap`.** `resume --docker-reap caller|all|all-but-kept` changes the
run's [recorded setting](#docker-reap); without the flag the recorded one is
kept.

<a id="the-launch-record"></a>**The launch record.** `start` writes what it puts
on the host (workspaces, image, network) to
`<registry>/configs/<run>/launch.json`, which the job cannot write. With an
intact record `resume` takes those three from it, or `--image` and
`--network`, never from the run directory's `host.json`, and it moves no legacy
token file. Once the new container is up it writes what it ran there; a failed
`docker run` leaves the record as it was, and a record it could not read back
(larger than 64 KiB) exits `2` before `docker run`.

<a id="mounted-paths"></a>**The mounted paths.** Before it changes anything,
and again just before `docker run`, `resume` checks what it is about to mount:
each workspace and each LLM wiring source that is a path must exist and resolve
to the path recorded for it, and the run directory, the config directory and its
`run-secrets` and `record` directories must have no symlink below the state
directory (the state directory itself may be one). Otherwise `resume` exits `2`
and names the path; put it back as it was and resume again. A refusal at the
second check comes after the old container was removed, starts none and leaves
the launch record as it was. A missing `run-secrets` or `record` directory is
created again.

This protects the records only while **no writable mount of the run** (a
workspace, or an LLM profile mount without `:ro`) **contains the state directory,
or contains, is or lies inside the run's config directory**. Such a mount is not
refused: `start` and `resume` print one warning line on stderr that the job can
change ralphd's own records, and exit as they would otherwise. The run is then
outside that protection, as is a job with docker access, a config directory that
someone edits by hand, and another process that writes the same folders and swaps
a path between the check and the mount.

<a id="resume-without-a-record"></a>**A run without an intact record** (one
from before 0.44.0, or a record that is missing, damaged, cut short, a symlink,
another run's or incomplete) is not resumed from `host.json`. `resume` exits
`2`, changes nothing and names the record's path, why it is not intact and the
options to add. Give the whole launch choice:

| what | options |
|---|---|
| the workspaces | `--workspace DIR[:NAME]` (repeatable, spelled and checked as at `start`; two or more each need a name of their own) or `--no-workspace` |
| the image | `--image REF`, or `--default-image` (`job.yaml`'s `base_image:` recipe rebuilt, else `ralphd:dev`; refused with exit `2` for a `dockerfile:` recipe) |

```bash
ralphctl resume <run-id> --workspace ~/src/project --image ralphd:dev
```

`--network` stays optional; without it the run gets docker's default network. A
partial choice is refused, naming what is missing. A run whose `start` was cut
short before it wrote `job.yaml` gets the same message, but no option is enough
for it: start the run again. The resume then records what
it ran, so the next one needs no options; with an intact record `--workspace`,
`--no-workspace` and `--default-image` exit `2`. An old run's `host.json`, in
its run directory, names the workspaces, image and network it used; check them
before you copy them into the options, since the job could write that file.
When the run's label prefix is not known either, one message names both and the exit code is `5`.
`doctor --fix` chooses nothing, so it cannot resume such a run: it reports it as
[refused](#refused-and-busy).

**One launch at a time.** `start` and `resume` (`doctor --fix`'s automatic
resume too, which [does not wait](#refused-and-busy)) hold the run's `launch.lock`, in
the same directory, until `launch.json` and `host.json` are written; the file
goes when they release it. A second
`resume` waits for it and then makes its checks again: it exits `5` when it
finds the first one's container running, and `2` when the `start` it waited for
failed (`3`, "run not found", when it comes after that `start` has cleaned up)
or has only just made the run's directories with no container of the run
running, under any label prefix. A running container gives `5` before the launch
record is read, whatever state that is in, also when an earlier launch of a
reused id left it, under this installation's prefix or under the literal name `ralphd-<run-id>` (one
under a prefix that the installation no longer has, and no record names, is not
looked for: exit `2`). The container's name comes from `namespace.json`: when that
file cannot be read or is invalid, docker is not asked, and the `5` names the
file instead of the running container. An
established run whose run directory was emptied keeps its checks: `5` when its
label prefix is not known or the container is another installation's, and only
then `2` when its launch record is not intact either. A lock still held after ten
minutes exits `5`, with a message to try again when that launch ends.

<a id="the-endpoint-record"></a>**The endpoint record.** `start` and `resume`
record where the run's API is in `<registry>/configs/<run>/endpoint.json`, which
the job cannot write: the run id, the full id of the job container and the
`--api-bind` address and port. `start` writes it once the container is up.
`resume` removes the old record before it replaces the container and writes the
new one once the new container is up; when the old one cannot be removed it exits
`2` and starts no container. A record that cannot be written (or a container
whose full id docker did not give) does not fail the launch: the container keeps
running, there is no record, the exit code is that of the launch, and one warning
on stderr names the `ralphctl repair <run-id>
--record-address` call that [records the address](#record-address). With `--no-detach` the
command then says that it cannot follow the run, leaves it running and exits
`1`; it reports no verdict, since the one on disk may be an earlier launch's. A
run from before the record has one after its next `resume`.

`--image`, `--port`, `--api-bind`, `--network` (defaults
to the launch record's network), `--no-detach` mirror
`start`'s flags of the same name. `--image` on `resume` pins as always; with no
flag, `resume` **reproduces the image this run started on** — the reference and
content id in the run's launch record (`imageId`; a run without an intact
record takes `--image` or `--default-image`), reused without hashing
or building anything, even after the sources or the Dockerfile changed. When
that image is gone from the daemon, only a `base_image:` recipe recorded in
`job.yaml` is rebuilt, with a warning; with a `dockerfile:` recipe or none,
`resume` exits `2`, names the image and needs `--image`. The full ranking is
under "Resuming on the same image" in `start` above.
The resolved `pi` config and creds/skills
are restored too, since the container entrypoint re-copies `/config/pi`
and the engine re-places `/config/creds` + `/config/skills` on every
startup. A bare `--forward-env`/`--llm-env`/`--env` from the *original*
`start` is replayed too, from `env-wiring.json` (the bullet above) — and it
has to be, since `resume` has no such flags of its own to pass those values
again with.

**A run with callbacks.** While `resume` replaces the container of a run that
has a registration, it also holds that run's callbacks **launch lock**, a
`flock` in the callbacks directory, taken after `launch.lock`: from before it checks whether the container is running,
across the port retries of `docker run`, until the new container's id is stored,
and never while it follows the run (`--no-detach`). A second `resume` waits for
the lock and checks after it has it. While the lock is held, the [callback
process](#the-callback-process) looks for no ending of the run and decides on no
call that delivers one. A call with an ending that was decided before is started
first, and `resume` waits for that, not for the command. In the same way it waits
for a look at docker to be started, not for docker's answer, and a look that is
under way when `resume` takes the lock is discarded. The run's other events go out
as usual, except to a callback registered meanwhile, whose first call waits for
the lock. Just before `docker run`, in one write, `resume` adds the new launch,
which makes idle registrations live again, and notes the previous launch's
ending when the record holds none; a failed `docker run` takes both back, and an
ending that was there before stays. A `resume` that stops earlier has written
nothing for the callbacks. It then makes sure that the callback process runs. A
`resume` that cannot update the callbacks says so on stderr and keeps its exit
code. `doctor --fix` resumes the same way. If `resume` dies, the kernel releases
the lock and docker is asked about the new container, so a run that never got
one is reported as `container_died`. Limits: a first `on-event <run> --exec`
that races a `resume` can take the previous launch's ending for the current one,
so **register after `resume` has returned**; a resume by an older `ralphctl`, or
from another user's account, adds no launch, so its wake-ups and ending may not
be delivered. For a run without a registration, `resume` does nothing of this and
says nothing, also when the callbacks directory cannot be used: if the run file
cannot be looked up, only a registration of the run that can be read tells it that
the run has callbacks. If there is none to be read, a run that has callbacks is
resumed like one without, and its wake-ups and ending may not be delivered. Beside
a run file, a registration that cannot be read counts as the run's. Stated limit:
`resume` relies on the callbacks directory being laid out as `ralphctl` made it, so
when a part of it was replaced or removed by hand, for example `runs` by a link that
leads nowhere, `resume` may leave out the warning or print one that is not needed,
while the run itself resumes as usual.

Exit codes: `3` unknown run, `5` the run's container is still alive (a live
engine already holds the run dir's flock; `abort`/`stop` it first), `2` a
malformed `--iterations` value, both docker flags, or recorded/requested docker
access whose socket is missing or not a socket, `1` the underlying
`docker run` failed.

### `ralphctl config get <key>` / `ralphctl config set <key> <value>`

Registry-wide defaults (PRD req 25), persisted at `<registry>/config.yaml`
(created on first `set`). Recognized keys: `image`, `base_image`, `dockerfile`
(the three image supply points, ranked as one unit — see "The job image"),
`on_complete`
(`idle`/`exit` — validated on `set`), `default_llm_profile` (any string;
`ralphctl doctor` resolves it as an LLM profile name, see below), `network`
(any string; same values `--network` accepts, e.g. `host`), `auto_resume`
(`true`/`false` — validated on `set` and stored as a real boolean; the
registry-wide default for `start --auto-resume`), `price_strategy`
(`none`/`aws` — validated on `set`; the registry-wide default for
`start --price-strategy`), `input_timeout_min` (minutes before a park's first reminder, `0` = one every 24 hours; validated
on `set` as a non-negative number; the registry-wide default for
`start --input-timeout`), and the two keys that decide which models a job
runs (#52): `model` (any pi `provider/model-id` string, used by any hat with
no per-hat override) and `thinking` (any string `pi --thinking` accepts).
`model_strategy`/`fast_model` are retired (task 006): `config set` refuses
both with exit `2` naming the job.yaml `models:`/`model_overrides:`
replacement, never a silent no-op.

The per-hat table itself (task 008) is **not** a `config set` key -- it is a
table, not a scalar, so (like `pricing:` below) it is edited directly as a
nested `models:` (or `model_overrides:`) mapping in `<registry>/config.yaml`:

```yaml
models:
  planning: amazon-bedrock/eu.anthropic.claude-opus-5
  worker:   amazon-bedrock/eu.anthropic.claude-sonnet-5
```

`ralphctl start` merges this in as the registry-wide fallback for `--model-for`
(see above): explicit `--model-for` flag > `--template`'s own `models:` key >
this registry `models:` key, merged key by key rather than replaced whole.

For `model` and `price_strategy` a **named LLM profile** can
state a value too (see [llm-profiles.md](llm-profiles.md)); a registry-wide
value beats it: a profile answers *where do I route and with what
credentials*.

- `get` prints `<key>: <value>`, or `<key>: (unset)` if the key has never
  been `set` — this is not an error (exit `0` either way).
- `set` overwrites just that one key in `config.yaml`, leaving any other
  keys already set untouched.
- An unrecognized key exits `2` (both `get` and `set`) naming the expected
  keys; an invalid `on_complete`/`auto_resume` value on `set` also exits `2`
  and leaves `config.yaml` unchanged.
- `--json` on `get`/`set` prints `{"key": ..., "value": ...}` (`value` is
  `null` for an unset `get`).

`ralphctl start` layers these in as the **registry-wide fallback** for the
same-named flags (`--image`, `--base-image`, `--dockerfile`, `--on-complete`,
`--network`, `--auto-resume`,
`--price-strategy`, `--model`,
`--thinking`)
and for `--llm`
(via `default_llm_profile`), between an explicit flag/`--template` value and
the hardcoded built-in default: explicit flag > `--template` > `ralphctl
config` default > hardcoded default. `llm test`/`doctor`'s own
`--image` flags are unaffected (still default to the hardcoded image), and
`resume`'s prefers the image the run recorded (see `resume` below). Note
that for the three image keys there is no hardcoded final fallback on `start`:
with nothing set anywhere, `start` builds `ralphd:<hash>` from source instead of
selecting a tag, and the three are ranked *as one unit* rather than key by key
(see "The job image").

#### Per-hat model table (`models:`/`model_overrides:`, task 008)

Unlike the scalar keys above, the per-hat table is not one flag/`config
set`/hardcoded-default ladder: it is a table that **merges key by key**
across three levels (a hat one level names and a lower level does not still
survives) rather than one level replacing the last outright --
`--model-for HAT=REF` (`start`, repeatable) > a `--template`'s own `job.yaml`
`models:`/`model_overrides:` key > `<registry>/config.yaml`'s own `models:`/
`model_overrides:` key (edited directly, like `pricing:` below -- there is
no scalar `config set` for a table) > absent, i.e. each hat falls through to
`model_for`'s other rungs (the bare `model` field, then pi's own default).
See `--model-for` above and "`ralphctl config get/set`" above for both
settable levels.

#### Per-hat harness (`harnesses:`)

Each hat runs on one agent harness, `pi` (the default), `claude-code` or `codex`. A hat's
tiers share its harness. `start` resolves the table in this order, weakest to
strongest, merging per hat: the LLM profile's `harness:` (every hat), then
`<registry>/config.yaml`'s `harnesses:`, then the `--template`'s `harnesses:`,
then each `--harness-for HAT=NAME`. The result, with all nine hats, is written
to `job.yaml`; `ralphctl docs <run> job.yaml` shows it unmasked.

```yaml
# job.yaml (or --harness-for HAT=NAME / a --template / <registry>/config.yaml)
harnesses:
  worker: claude-code
  review: pi
```

`ralphctl status` and `status --json` name each hat's harness at the end of
its provisioning line (the hub shows it in the `harness` column of its
provisioning table), for example `worker    anthropic/claude-sonnet-5  [claude-code]`;
each tier rung line (`worker.hard`, ...) carries the same `[harness]` suffix,
the hat's, since a tier has no harness of its own.
A `claude-code` hat must use an `anthropic/*` model ref (or none), or an explicit
ref mapped by the profile's `anthropic_compatible` `models`: a mapped ref passes
whatever its prefix when both the declared endpoint and token variables are set,
and fails closed (`claude_code_endpoint_not_configured`) when either is unset. The
engine refuses any other (unmapped non-`anthropic/`) ref at start with exit `5`,
naming the hat, the tier, the ref and the harness.

#### Per-(hat, tier) override table (`model_tiers:`, task 002)

One axis over from the per-hat table: `model_tiers:` names one bundle per
`(hat, tier)` rung instead of one bundle per hat, so a `worker` task escalated
to `hard` can provision a different model than that same hat's `trivial`/
`normal` rungs -- see [SPEC.md](../SPEC.md) §4.7 for the resolver
(`tiers.resolve_bundle`) this table feeds. Same merge discipline as `models:`,
one level over: `--model-for-tier HAT:TIER=REF` (`start`, repeatable) > a
`--template`'s own `job.yaml` `model_tiers:` key > `<registry>/config.yaml`'s
own `model_tiers:` key (edited directly, like `pricing:` below) > absent,
i.e. that rung falls through to `models:`/`model_overrides:`'s plain per-hat
answer, never to some other tier's rung. A `job.yaml` naming only `model`/
`models:` needs no `model_tiers:` entry at all -- every rung of every hat's
ladder collapses to that one bundle, and `ralphctl status`/`status --json`
render the collapsed single-rung row exactly as they did before this table
existed; a hat with at least one configured rung instead renders one line per
tier, labelled `<hat>.<tier>` (`state.format_provisioning_lines`, the one
formatter `ralphctl status`/`status --json` call; the hub renders the same
rows as a table with `trivial`/`normal`/`hard` columns). A leaf
is either a plain model ref string or a mapping naming `model`/`thinking`/
`effort` explicitly, the same shape family `thinking_overrides:` speaks:

```yaml
# job.yaml (or --model-for-tier HAT:TIER=REF / a --template / <registry>/config.yaml)
model_tiers:
  worker:
    hard: amazon-bedrock/eu.anthropic.claude-opus-5   # escalated rung only
  verify:
    trivial: {model: aigw-openai/openai.gpt-5.6-sol, effort: low}
    hard:    {model: aigw-openai/openai.gpt-5.6-terra, effort: high}
```

See `--model-for-tier` above and "`ralphctl config get/set`" above for both
settable levels.

#### Spend caps

`spend_caps:` bounds dollars per hat and for the whole run (#321). It has two
maps, `overall` (the run so far) and `per_approach` (one approach), each from a
hat name or provider name to a positive USD amount. The hat names are
`planning`, `worker`, `verify`, `review`, `plan_review`, `reflect`, `router`,
`steer`, `verdict_gate`, `brief` and `total` (every hat together). A provider name is
the provider half of a `provider/model` ref and matches
`^[a-z0-9][a-z0-9._-]*$`, for example `aigw-openai`; a key spelled as a hat
name is that hat. Anything else is refused with the hat names, `total` and the
provider shape.

```yaml
# <registry>/config.yaml, or a template's job.yaml
spend_caps:
  overall:      {review: 20, total: 150, aigw-openai: 60}
  per_approach: {worker: 5}
```

Resolution is per hat and per level, weakest to strongest: the registry
`config.yaml`, then the template's `job.yaml`, then `--spend-cap HAT=USD`
(overall) and `--spend-cap-approach HAT=USD` (per approach), both repeatable.
A flag for `review` overall replaces only the overall `review` entry.

`start` writes the result to the run's `job.yaml`, each entry with the layer
that set it (`registry`, `template`, `flag`; `ralphctl budget <run> --spend` and
`--spend-approach` write `budget`):

```yaml
spend_caps: {"overall": {"review": {"usd": 20.0, "source": "flag"}}}
```

The engine reads caps from there and nowhere else. A run with no caps writes
no `spend_caps:` key.

A cap on a hat whose resolved model has no rate in the operator `pricing:` map
or the `price_strategy` table is refused: `start` exits `2` naming the hat, the
model and `no price in the pricing chain`, before any run directory exists. A
`total` cap is refused when any hat of the lineup is unpriceable, naming each.
A model declared in `pricing: free:` counts as priced.

A provider cap from the registry `config.yaml` or a `--template` may name a
provider that no model of the resolved lineup (each hat's plain model and every
tier leaf) runs on: `start` accepts it and records it in `job.yaml` with its
source, and it stays inert, because no iteration is ever charged to that
provider, so it never ends or pauses a run and no `spend.exhausted` names it. A
shared registry can therefore carry caps for providers a given run does not use.
`start --spend-cap` and `--spend-cap-approach` exit `2` for a provider none does,
listing the providers in use, every hat name and `total`; a key that is not a hat
name, `total` or a provider-shaped name (`Bad/Key`, `_x`) exits `2` from every
layer. A provider cap is also refused when a lineup model on that provider has no rate
in the pricing chain, naming each hat and model. `ralphctl budget --spend` and
`PATCH /config/budget` refuse a provider no lineup model is on the same way as
the flags (exit `2`, `422`).

The engine counts every finished iteration's spend per hat and for `total`, for
the run and for each approach, in `status.json`'s `spend` key: `costUSD` plus
the host-derived `costDerivedUSD` plus the list-equivalent price of a
subscription-billed iteration (`listEquivalentUSD`), so a subscription hat counts
at what it would cost at list price. The counters persist across `resume`, and a
0.38 run directory has them rebuilt from its iteration records when the engine
opens it.

The same spend is also counted per provider, for the run and for each approach,
in a `providers` map beside the hat counters: the provider of the iteration's
model (the text before the first `/`; a tier leaf counts under its own
provider). An unpriced iteration on a provider with a cap is charged at the
family rate, as for a hat cap. A 0.39 run directory has its provider counters
rebuilt from its iteration records' `model`; its hat counters are untouched. When the
run has a provider cap, `resume`'s
preflight and the offline `status`, `cost` and hub views of such a stopped run read the same
rebuilt counters (all of them, for a run dir with no `spend` key), so a spent provider cap shows its true amount, and `cost` lists a
provider cap's row for every approach those counters cover, even one whose hat
counters were never written.

A run with no provider cap rebuilds nothing: those same readers show the persisted
counters as 0.39 does, never replaying the iteration records, and a counter the persisted
`spend` document does not hold reads as zero. So a stopped hat-only (or `total`-only) run
with no `spend` key at all shows $0.00, while one whose `spend` document is present but
was last written before its latest iteration's record (the record lands before the
counter update) shows that document's counters, and the later iteration's cost is not in them.

Before every dispatch the engine holds the hat about to run to its own caps and
`total`'s, at both levels. A spent cap refuses the dispatch and holds the run
`exhausted` with the reason `spend:<hat>` (`spend:<provider>`, `spend:total`,
`spend:<hat>:approach` or `spend:<provider>:approach`), whichever hat was about
to run (a `steer` pass and the peer plan review included). That holds for a
per-approach cap with approaches left too: nothing is archived, and `budget`
followed by `resume` goes on in the same approach. "Every dispatch"
includes each internal retry of an iteration (infra fault, rate-limit wait,
provider refusal) and the router and contract re-ask calls. A paid attempt that
fails is checked again at once, ahead of any infra retry limit or outage budget
the same attempt reached, so a cap it spent holds the run under its
spend reason, not as an infra fault. A live iteration on a
capped hat is also held to its caps while it runs: once its running cost plus a
capped key's own prior spend (the hat's, the provider's or the run total's)
reaches that key's cap the iteration is interrupted (the same kill path as `iteration_timeout`,
its reply discarded, its files kept) and the dispatch check then finds the cap
spent. A cap warns at 80 % of itself through `spend.warning` (the `spend.warning`,
`spend.exhausted` and `spend.interrupted` events of a provider cap carry
`kind: provider` and the provider name in `hat`; `spend.unpriced` keeps the hat
that ran in `hat` and adds `kind: provider` and `provider` when the model's
provider carries a cap; a hat's events keep their fields), and `spend.warning`
and `spend.exhausted` are POSTed to the configured `notifier_url`. A run with no
caps does none of this and writes no spend event.

`ralphctl budget <run> --spend` / `--spend-approach` lifts or removes a cap, and
`ralphctl resume <run>` of a spend-`exhausted` run is refused, naming each cap
still spent, until every cap is above its spend (see `budget` above).

#### Optional host-side pricing map (`pricing:`)

Some gateways bill tokens and report no price at all, which ralphd records as
*unknown* rather than `$0` (#10). `pricing:` in `<registry>/config.yaml` lets
you supply the missing rates yourself -- the only way to get a real number for
a gateway-local alias like `aigw-openai/gpt-5`, which no upstream pricing table
can know. It is a nested mapping, so it is edited in `config.yaml` directly
rather than through `config set` (which only takes scalar keys):

```yaml
pricing:
  aliases:
    "aigw-openai/*": "openai/*"            # trailing-* keeps the tail
    eu.anthropic.claude-opus-5: anthropic/claude-opus-5
  models:
    "openai/gpt-5": {input: 1.25, output: 10.0, cacheRead: 0.125}
    "anthropic/*":  {input: 3.0, output: 15.0}   # family default
  free:
    - "ollama/*"                           # declared free: a $0 here is real
```

Rates are USD per **million** tokens, keyed like the usage counters
(`input`, `output`, `cacheRead`, `cacheWrite`); an absent cache rate falls back
to the `input` rate rather than to a silent `$0`. An exact model key beats a
wildcard one, and the longest wildcard prefix wins.

`free:` (v0.6) is a list of model-id patterns you **declare** cost nothing,
matched with the same rules after aliasing. It exists because a provider
quoting exactly `$0` for billable tokens is not evidence of a free route --
some gateways quote zero when their model definition carries no rates, so an
undeclared zero is treated as *unknown* (`costZeroQuoted`, see `docs/api.md`). A declared-free route keeps
printing `$0.00`. A `pricing:` map may consist of `free:` alone.

- `ralphctl start` **inlines** the map into the run's `job.yaml` (`pricing`),
  so the rates a run uses are the ones it started with and survive every later
  `resume`; a single run can also be pointed at a map with
  `RALPHD_PRICING='{"models": ...}'`. The resolved table is visible in
  `GET /config` (`pricing`).
- It is consulted **only** when the provider quoted no price (which since v0.6
  includes a quote of exactly `$0` over billable tokens, unless the route is
  declared `free`), and the result is
  published separately as `costDerivedUSD` (never merged into `costUSD`) and
  rendered as `~$0.45 derived` everywhere (`status`, the `logs` footer, the
  hub) -- a derived cost is never passed off as a provider-reported one.
- No map configured (the default) changes nothing: unpriced traffic stays
  `unavailable`, never a guessed number.

#### Built-in AWS Bedrock rate table (`builtin-aws-bedrock`)

Hand-writing `pricing:` is why it is usually unset, and it is unnecessary for
the most common unpriced route: an AIGW-style gateway in front of Bedrock bills
exactly Bedrock list price, so ralphd ships those rates itself
(`src/ralphd/engine/pricing_aws.py`, v0.6, #14). A cost computed from it is
still **derived** (`costDerivedUSD`, `~$0.45 derived`) -- a built-in table is
not a provider quote -- and an operator `pricing:` map always wins over it.

**Selecting it: the `price_strategy` knob (v0.6).** The table is consulted only
when a run opts in, because a number ralphd invented must never appear beside a
run that never asked for one:

```console
$ ralphctl start --prd prd.md --price-strategy aws     # this job
$ ralphctl config set price_strategy aws               # every job on this host
```

Accepted values are `none` (the default: an unpriced route stays
`unavailable`) and `aws` (the built-in Bedrock table may derive a cost). The
resolution order is the usual one — explicit `--price-strategy` >
`--template`'s `job.yaml` > `ralphctl config set price_strategy` >
the `--llm` profile's own `price_strategy:` (see `docs/llm-profiles.md`: a
gateway profile is what knows which table bills its routes) > the engine
default `none`. `start` writes the resolved value into the run's `job.yaml`
(`price_strategy`), so `ralphctl resume` keeps the strategy the run started
with instead of re-deriving it from the resuming shell. A single run can also
be pointed at a strategy with `RALPHD_PRICE_STRATEGY=aws`, and the effective
value is visible in `GET /config` (`priceStrategy`). An unrecognised value
in `job.yaml`/the env degrades to `none` with a warning in the engine log
rather than failing the job — the fallback can only withhold a derived number,
never invent one — while `--price-strategy`/`config set` reject a bad value up
front (exit `2`).

What the table does, and deliberately does not, resolve:

- The `<provider>/` segment pi and the gateways prepend
  (`amazon-bedrock/`, `aigw-openai/`, `bedrock-mantle/`, ...) is **aliased
  away**: it carries no pricing information, and the same
  `openai.gpt-5.6-sol` costs the same through either gateway.
- The region segment (`eu.`, `us.`, `jp.`, `au.`, `global.`) is **kept**: EU
  sits ~10% above us-east and some ids differ far more, so
  `eu.anthropic.claude-opus-5` has its own entry rather than borrowing
  us-east's price.
- An id the table does not know resolves to **nothing**, so the cost stays
  `unavailable` instead of borrowing a neighbouring model's or region's rate.
- A `0` cache rate is never stored; as with an operator map, an absent cache
  rate falls back to the `input` rate rather than to a silent `$0`.
- Lookups go through the same `PricingMap` rules as an operator map (one alias
  hop, exact key beats wildcard, longest wildcard prefix wins).
- A few gateway-routed ids that pi-ai's Bedrock data does not list yet
  (`openai.gpt-6-sol`, `openai.gpt-6-luna`) are priced from a short hand-kept
  `GATEWAY_RATES` table beside the generated one, at OpenAI list price × 1.1
  (the markup the generated `openai.gpt-6-astra` rate carries). A generated
  entry for the same id wins, so a refresh that starts listing one retires it.

**Which table produced a rate (v0.6, #14).** With `price_strategy: aws` the two
tables are *layered*, never merged: the operator's `pricing:` map is consulted
first and the built-in table only answers ids the operator map does not cover,
so exactly one table prices any given message (never a sum of both) and its
identity stays visible. `GET /config` reports it as `priceTables`:

```json
{"names": ["operator map", "builtin-aws-bedrock"],
 "answers": "operator map, then builtin-aws-bedrock",
 "tables": [{"name": "operator map", "models": 2, "aliases": 1, "free": 0},
            {"name": "builtin-aws-bedrock", "asOf": "...", "stale": false, "models": 114}]}
```

`answers` reads `neither` when nothing can price the run's routes -- which is
precisely why such a cost renders `unavailable` rather than `$0.00`. Both
triggers reach the derivation: a provider that quotes **no** cost block, and
one that quotes an implausible `$0` beside billable tokens (the live AIGW case). A route declared free in `pricing:`
`free:` is still free: a declaration outranks every rate table, built-in ones
included.

**Which id gets priced (v0.6, #14).** The ref the job pinned (`model:`, or a
per-phase `models:` entry) if there is one -- an operator naming a ref is
choosing which rate applies, so an unknown pinned ref reports `unavailable`
rather than borrowing the rate of whatever the gateway routed to. When nothing
is pinned, pi picks its own model and the rate is looked up against the id pi
*reported* using (`status.json`'s `model`, `meta.json`'s `modelResolved`) -- so
`price_strategy: aws` derives money for an unpinned run too, which is the shape
most real runs have.

**Provenance, as-of date and refresh.** The rates mirror pi-ai's bundled
Bedrock provider data (`@earendil-works/pi-ai/.../data/amazon-bedrock.json`,
the same numbers pi itself prices a request with), cross-checkable against
<https://aws.amazon.com/bedrock/pricing/>. The mirror is generated, carries a
machine-readable as-of date (`pricing_aws.AS_OF`) and reports its own
staleness (`pricing_aws.staleness()`: `asOf`, `ageDays`, `staleAfterDays`,
`stale`, `source`, `sourceVersion`, `refresh`) -- a rate table with no as-of
date is a future lie, so building the map logs a warning once it is older than
`staleAfterDays`. AWS changes prices; refresh with:

```console
$ python tools/refresh_bedrock_rates.py            # rewrite the table + as-of date
$ python tools/refresh_bedrock_rates.py --check    # non-zero if out of date
```

#### Who pays (`billing:`, #298)

`ralphctl cost`, `ralphctl status` and the hub group a run's cost **by payer**
when its `job.yaml` carries a `billing` block. `start` writes that block from,
for each of payer and basis, the first of: `--billing-payer`/`--billing-basis`;
the `--llm` profile's own `billing:` (see `docs/llm-profiles.md`); the
fallback (the profile name, `metered`). For `--llm host` the middle rung is a
`billing:` mapping in `<registry>/config.yaml`, edited directly like
`pricing:` above (there is no `config set` key for it):

```yaml
billing:
  payer: Home subscription          # payer for --llm host [default: host models.json]
  basis: subscription               # metered|subscription|chargeback|free [default: metered]
  subscription_payer: Claude Max    # label for claude-code hats under a non-claude-code
                                    # profile or host [default: claude-code subscription]
```

Set `basis: subscription` when the host's `models.json` logs in with a
subscription OAuth, so its traffic reports `$0` with a list-equivalent. The
block is validated at every `start`, whatever `--llm` says; an unknown key or
basis, or a blank label, exits `2`. `subscription_payer` applies to every
named profile too: a `claude-code` hat bills the subscription (unless its model is
opted into an `anthropic_compatible` endpoint, which bills the profile's own
payer on the block's basis), so a
`claude-code` hat in a run on a gateway profile is stamped with this label.
`--llm none` writes no `billing` and is never grouped; giving
`--billing-payer`/`--billing-basis` with it exits `2`. Like `pricing`, the
block is inlined into `job.yaml`, so `resume` replays it and a later profile
edit never rewrites a run's history; it is never written to
`llm-wiring.json`. A run started before 0.32.1 has no block and keeps its old
layout, including after a resume on 0.32.1.

### `ralphctl doctor`

Preflight checks (`checks` in `--json` output; overall `ok` is the AND of all
of them, exit code `0`/`1` accordingly):

- `docker` — the docker daemon is reachable.
- `--prd <file>` (optional) — also prints the same `rubric: ...` line
  `start` prints (task 005, PRD requirement A.3), resolved against the
  current directory, for a PRD file this checkout can read; silently
  omitted when `--prd` is absent or unreadable. Warns on stderr on a
  referenced rubric path that does not resolve, exactly like `start`.
- `image` — the job image is **available**: present on this daemon, or
  something ralphd can build from this source tree. (Before v0.6 this was
  bare presence, which failed a fresh checkout for an image `start` would
  have built anyway and passed for a pinned reference years older than the
  source.) A pinned reference that is missing still fails the check — a pin is
  run as-is, never built, so a run on it cannot start.
- `registry` — `~/.ralphd` (or `$RALPHD_REGISTRY`) is writable.
- `pi_host_config` — `~/.pi/agent/settings.json` exists (needed for `--llm host`).
- `default_llm_profile` — the registry's `default_llm_profile` (set via
  `ralphctl config set default_llm_profile <name>`; defaults to the builtin
  `host`, which — like `none` — always trivially "resolves") resolves
  cleanly on the host: every `${env:}`/`${file:}`/`${cmd:}` reference in
  `<registry>/llm-profiles/<name>.yaml` succeeds. On failure, `--json`'s
  `defaultLlmProfileError` names the profile and the offending reference.
- `registry_schema` — no malformed registry entries: every
  `<registry>/llm-profiles/*.yaml` parses as YAML, and every run's
  `status.json` parses as JSON with a `schemaVersion` this build recognizes
  (not newer than the engine's own, PRD req 18). A link in place of a
  `status.json` is not followed and is listed as unreadable. Failures are listed in
  `--json`'s `registryIssues` (also the human report, under `! registry
  schema issues:`).

- `claude_code_runtime` — the job image carries the Claude Agent SDK and a
  Claude Code CLI at or above `CLAUDE_CODE_MIN_VERSION` (`2.1.312`). `doctor`
  runs `python -m ralphd.harness.claude_code --probe-version` in the image
  (`docker run --rm --entrypoint python <image>`; `python` is the engine's
  interpreter in both the base and the derived image) and compares the CLI
  version it reports. An SDK or wrapper import failure, or a CLI below the
  minimum, fails the check and the report line names the minimum. When the
  image cannot be probed (docker down, image absent, a derived supply with no
  single tag, an unparseable answer) the check is report-only: the line
  `! claude_code_runtime: not probed (<why>)` appears and `checks` carries no
  `claude_code_runtime` key.
- `codex_runtime` — the job image carries a Codex CLI at or above
  `CODEX_MIN_VERSION` (`0.156.1`). `doctor` runs
  `python -m ralphd.harness.codex --probe-version` in the image (`docker run
  --rm --entrypoint python <image>`) and compares the CLI version it reports
  with `ralphctl`'s shared version helper. A Codex that meets the minimum
  passes. A missing or too-old Codex fails the check (the report line names
  the minimum and the version found) when a registry job runs a hat on
  `codex`: a non-terminal run's `job.yaml`, a template's `job.yaml`, the
  registry `config.yaml`'s `harnesses:`, or the default LLM profile's
  `harness:` names it. When no registry job uses `codex` the same finding is
  advisory: the line `! codex_runtime: <problem> (advisory: no registry job
  runs a hat on codex)` appears and `checks` carries no `codex_runtime` key,
  so an operator who never uses `codex` is not failed for an image without
  it. When the image cannot be probed (docker down, image absent, a derived
  supply with no single tag, an unparseable answer) the check is report-only:
  `! codex_runtime: not probed (<why>)`, and no `checks` key.

Two dangling-container checks, in both directions — always **non-fatal**
(report-only; never affect `ok`/the exit code):

- `strayContainers` — containers labeled `<prefix>.run=<id>`, under the
  installation's own [label prefix](#installations-and-the-label-prefix), with no matching
  run dir at all (leftovers from `--allow-docker` jobs that were never
  reaped, or a manually deleted run dir).
- `keptContainers` — those of them labelled `<prefix>.reap=no`, as
  `{id, runId}`, only when there is one. They are listed as information: they
  are no stray, count as no problem, and no removal is suggested. A container
  is never listed for lacking a label.
- `danglingRegistryEntries` — the reverse: a run dir whose `status.json`
  records a non-terminal state (`starting`, `running`, `paused`,
  `awaiting_input`, `finishing`, `exhausted`, or the state in which
  0.35 left a run held at its deadline) while no container is
  running for it — either none exists at all (killed or `docker rm`'d outside
  `ralphctl`) or one exists that has **exited** (issue #31).
  Reported as `{runId, container, liveness}` (`liveness`: `"absent"`,
  `"exited"` or `"unknown"`, as for `repair`); the human report prints the **shared
  remedy line** described under `repair` below (task 025) — resume first,
  `repair --set-state aborted` as the alternative — naming the actual run
  id, so `doctor` and `repair` can never recommend different next commands
  for the same run. The same check (one implementation) backs `repair`'s
  per-run dangling-container diagnosis.

  ```
  ! registry entries recorded running with no live container:
      myrun  container=ralphd-myrun (absent)
        the container died or was removed outside ralphctl; continue it with `ralphctl resume myrun`, or record it as over with `ralphctl repair myrun --set-state aborted` (writes a reason naming the vanished container)
  ```

  (one line per entry; wrapped here for the page width)

#### Operator skill (task 023, requirement R)

Also always report-only (never affects `ok`/the exit code): whether
`skills/ralphd` (the shipped operator skill `ralphctl skills install` places)
is actually on this machine, checked the same two agent layouts `install`
auto-detects (pi first) via the same discoverability rule `install` verifies
its own copy against.

```
  operator skill: installed
! operator skill: stale (built from 0.12.0)
  operator skill: missing
```

`--json`'s `operatorSkill` is `{"status": ..., "path": ..., "installedVersion": ...}`:

| `status` | meaning |
| --- | --- |
| `installed` | discoverable, and either its `.ralphd-skill-stamp.json` names this `ralphctl`'s own `__version__`, or there is no stamp at all (placed some other way -- there is then no version claim to call stale) |
| `stale` | discoverable, and its stamp names an **older** version than this `ralphctl` -- `installedVersion` in `--json`, `(built from <version>)` in the human line |
| `missing` | not discoverable at either agent layout |

Marked `!` only for `stale` (news to act on, matching the job-image line's
rule) -- `missing` is not a fault, since not every host running `ralphctl`
also drives a coding agent through it.

#### Job-image staleness (#20 H4)

Beyond "does an image exist", `doctor` answers *is the image this host runs
jobs on the one this source tree builds?* — it hashes the image inputs
(`container/`, `pyproject.toml`, `src/ralphd/`; see
[architecture.md](architecture.md)) and compares that hash with the tag in use.
One line in the human report, `imageStaleness` in `--json`:

```
! job image (stale, from RALPHD_IMAGE): ralphd:aaaaaaaaaaaa was built from different image inputs than this source tree, whose job image is ralphd:867111e69aec -- a run on ralphd:aaaaaaaaaaaa executes an engine that is not this source
```

The line is prefixed `!` only when it is news to act on (`stale`/`missing`).
Four verdicts, because two would have to lie:

| `staleness` | meaning |
| --- | --- |
| `fresh` | the reference is `ralphd:<hash>` and the hash **is** this source tree's |
| `stale` | it is `ralphd:<hash>` from some *other* source tree — a run on it executes an engine that is not this checkout |
| `missing` | not on this daemon. If it is this tree's own tag, the next `start` builds it (the check still passes); otherwise nothing here builds it |
| `unknowable` | it cannot be compared to a source hash at all — and is therefore never reported as up to date |

`unknowable` covers, deliberately: an operator pin / registry reference /
hand-built tag (`ralphd:dev`); a **derived** `ralphd-derived:<hash>`, whose hash
covers its base image as well as ralphd's source; a **base**
`ralphd-base:<hash>`, whose hash covers an operator's build context; and an
install with nothing to hash — neither a checkout (no `container/Dockerfile`)
nor packaged image inputs. The three tag namespaces are never compared with
each other. A `pipx` install *is* comparable: its package data hashes to the
same source hash a checkout does, so it gets a real verdict, and `inputs` says
where that hash came from.

`imageStaleness` fields: `image` (the reference reported on, `null` when the
registry supplies a `base_image:`/`dockerfile:` and the job image is therefore
a derived tag that does not exist until `start` derives it — the base is named
in `imageBase` instead of a tag being guessed), `imageKind`
(`default`/`derived`/`base`/`unhashed`/`none`), `imageHash` (the comparable
hash, `null` when there is none), `imageSource` (task 036's provenance word for
a run's recorded image), `sourceHash`/`sourceImage`/`sourceRoot` (this tree's
hash, the tag it produces, and where it was hashed), `inputs` (where this
install's image inputs came from: `checkout`, `packaged` — a wheel/pipx
install's own package data, also named in an extra report line — or `none`),
`present`, `staleness`,
`where` (which level supplied the reference: `--image` > `RALPHD_IMAGE` > the
registry's `image:` > this source tree's inputs) and `note` (the sentence the
human report prints — worded once, so text and JSON cannot disagree).

`--json`'s `runImageStaleness` applies the same verdict per **run recorded
non-terminal**, against the image that run's own `host.json` records (see
`resume` above): the literal "tag in use", and the case this check exists for —
a live run executing an engine that predates the fix it is watching for. It is
a hash comparison over run state, so it costs one file read per run and no
`docker` call, and it never claims an image is gone. Terminal runs are left out
(an image that was current while the run happened is not stale afterwards).
Stale runs — and only those — are listed in the human report, report-only:

```
! runs recorded non-terminal whose own job image is not this source tree's:
    myrun  ralphd:aaaaaaaaaaaa was built from different image inputs than this source tree, whose job image is ralphd:867111e69aec -- ...
```

Staleness never affects `ok`: running an old engine on purpose is supported
(`--image`), being unable to tell is not.

`--image REF` reports on `REF` instead of the reference this host would resolve;
with `--fix` it also pins the image auto-resumed runs restart on (by default
each run restarts on the image it recorded at start time, see `resume`).

#### Notifier-URL configuration (task 011, PRD requirement B.3, #197)

The `notify` hat tool is wired for every run — both hats carry it
unconditionally — so a run with no `notifier_url` configured (no
`--notifier-url` at `start`, no `job.yaml` `notifier_url:` key, no
`RALPHD_NOTIFIER_URL`) is one whose prompts can still reach the tool while
every call it makes is a guaranteed no-op (`hat_tools.send_notification`'s
own "no notifier URL configured" branch, which answers `ok=False` and emits
`notification.failed` rather than raising). The engine itself warns about
this exactly once, at startup, into that run's own `events.jsonl`; `doctor`
mirrors the same fact registry-wide, report-only, one entry per **run
recorded non-terminal**, exactly like `runImageStaleness` above it:

```
! runs recorded non-terminal with no notifier URL configured (`notify` calls are no-ops -- `ralphctl start --notifier-url`, the job.yaml `notifier_url` key, or RALPHD_NOTIFIER_URL):
    myrun
```

`--json`'s `unconfiguredNotifierRuns` is the plain list of those run ids.
Each run is judged on **its own persisted start-time state**, never on the
shell `doctor` runs in: the run's `job.yaml` `notifier_url:` key, or a
`RALPHD_NOTIFIER_URL=<value>` pair in the `--env`/`--forward-env` wiring
`start` recorded for that run (which is what actually reaches its engine
process as an environment variable). So exporting `RALPHD_NOTIFIER_URL` in
your own shell before typing `ralphctl doctor` changes nothing about what is
reported — it configured your shell, not any run. Never affects `ok`: an
operator who never wanted notifications configured is not broken.

#### `ralphctl doctor --fix` (self-recovery sweep)

`--fix` turns the `danglingRegistryEntries` report into an action: every run
recorded non-terminal whose container has vanished or exited **and** which is opted in
to `auto_resume` (the **default since v0.7**, or explicitly via `start
--auto-resume`, a template's `auto_resume: true`, or `ralphctl config set
auto_resume true`) is resumed through
exactly the same code path as an operator-typed `ralphctl resume <id>` — so
the fresh container reproduces the run's original wiring (run-dir/config-dir/
workspace mounts, the `--llm`/`--env` wiring recorded at start time, the
container name and labels under the run's recorded prefix) and cannot drift from it. Opted-out runs are still
**reported** but never touched.

`--json` adds `autoResume: {resumed: [...], skipped: [...], failed:
[{runId, error}], waiting: [{runId, attempts, nextAttemptAt}], gaveUp:
[{runId, attempts, reason}], operatorTerminated: [{runId, action, at,
reason}], recovered: [...]}` (`null` without `--fix`), plus `busy: [...]` when a
run was [busy](#refused-and-busy); the human report
annotates each dangling entry with `auto-resumed (auto_resume enabled)`, a
`not auto-resumed: auto_resume is off for this run` note above the usual
manual remedy line, the crash-loop guard's `not auto-resumed yet: crash-loop
backoff …` / give-up reason (below), `auto-resume FAILED: <error>`, or the
refused and busy notes below.
A run whose container is still alive is not dangling and is never touched.
One broken run cannot abort the sweep. `--fix` never changes the exit code:
it stays the AND of the preflight `checks` above.

<a id="refused-and-busy"></a>**A run that `resume` would refuse.** Right after a
run's opt-in, and before the crash-loop guard is asked, the sweep takes the
run's `launch.lock` and makes every check that `resume` makes before it changes
anything: the running container, the label prefix and the container's owner, the
[launch record](#the-launch-record), the image, the [mounted
paths](#mounted-paths) and docker access. A run that is refused there is not an
attempt: its `auto-resume.json`, `job.yaml` and containers stay as they were, and
it is never given up on for it. Its `failed` entry is `{runId, error, exitCode,
command}`: `error` is `resume exited <code>: ` and `resume`'s whole message,
`exitCode` is `2` or `5`, and `command` is the `ralphctl resume` to run once
the message's cause is cured, with the options to add when the launch record or
the image needs them. The human report says `not auto-resumed, no attempt
counted:` with both, and its summary counts these runs as `refused`, not as
`failed`. A failure after those checks, such as a failed `docker run`, is a
failed attempt and has `{runId, error}` only.

**A busy run.** A run whose `launch.lock` is held, by a `start` or a `resume`
that is under way, is not waited for: it is listed in `autoResume.busy`, the
report says `not auto-resumed: busy`, nothing of it is checked or changed, and
the sweep goes on to the next run. The next sweep looks at it again.

**Never resurrects a run you killed.** Self-recovery only ever restarts a run
whose container *vanished on its own*. Two carve-outs make that true:

* runs in a terminal state (`succeeded`/`failed`/`aborted`) are not dangling
  by definition and never enter the sweep — and the dangling condition is
  re-checked immediately before each resume, so a run that finished between the
  registry scan and the restart is reported as `recovered` and left alone, and
  one whose container came back is left alone as a refused run (exit `5`, it is
  still running);
* `ralphctl abort` and `ralphctl stop` also write the host's own record of the
  stop, `operator-stop.json` in the run's control directory
  (`~/.ralphd/control/<run-id>/`), which the job cannot write; so do `rm --force`
  and the hub's delete, and a successful removal takes it with the run. A run
  with a valid record of its own is reported under `operatorTerminated` and left
  alone, whatever became of the marker below.
* `ralphctl abort` and `ralphctl stop` record the operator's intent in the run
  dir as `operator-termination.json` (`{action, at, reason, source, class}`; the
  engine writes the same file the moment `POST /abort` arrives, so an abort
  whose container dies before it can write a terminal state is still marked).
  A run carrying that marker with `class: "operator"` is reported under
  `operatorTerminated` with `not auto-resumed: terminated by the operator …`
  and is never restarted, even with `auto_resume` on. `ralphctl stop --force`
  is the sharp case it exists for: it removes the container while `status.json`
  may still say `running`, which on disk is otherwise indistinguishable from a
  crash.

Either one is enough, and the stop lasts until a
[`resume`](#ralphctl-resume-run-id---iterations-n---rate-limit-wait-n) starts a
new container: that removes both, so a later crash is recovered. While the
host's record is there, a job that deletes its marker cannot have itself started
again; one that forges the marker only stays down. Limits:

- An ending that the run's own event log reports is still reported as the log
  has it.
- A `POST /abort` sent without `ralphctl` leaves no host record: when that engine
  dies before it records its ending, the callbacks read `container_died`.
- So does a run that an older `ralphctl` stopped, when the callbacks look at it
  only after the upgrade.
- A run that 0.45.0 stopped and an older `ralphctl` resumed keeps the host's
  record, so `doctor --fix` leaves it down after a crash until a `resume` by
  0.45.0 or later.

**But a self-inflicted kill IS resumed** (task 015, #46). A `SIGTERM`/`SIGINT`
that reaches the engine with no `POST /abort` behind it is recorded with
`class: "self-inflicted"` instead, and the refusal above asks the class, not
merely whether the file exists. The case this is for: an iteration that
`pkill`s its own supervisor, or takes down the job container from a sibling it
started -- an accident, and precisely what self-recovery should recover from,
whereas the pre-v0.7 reading stranded such a run forever. A marker with no
`class` field (written before v0.7) reads as `operator`, so an old run dir can
only ever be treated more conservatively, never less. Two consequences worth
knowing: the crash-loop guard below is what stops a run that kills itself every
time from looping, and **a raw `docker stop` of a job container** (bypassing
`ralphctl stop`, which posts `/abort` first) is indistinguishable from a
self-inflicted signal -- use `ralphctl stop` if you mean it to stay stopped.
A known limit: an engine that shuts down in order after such a signal receives it a
second time from its API server and records `class: "operator"`, so that run is
**not** resumed. Only an engine killed before the second delivery is.

**Crash-loop guard.** A run whose container dies seconds after every resume
(broken image, missing credential, corrupt run dir) must not be resurrected
forever, so each run's attempts are recorded in its run dir at
`auto-resume.json` as `{attempts, lastAt, maxAttempts, iterationsUsed,
gaveUp, reason}` and:

* consecutive attempts are spaced by an escalating backoff (30s, 2m, 10m,
  30m, 1h — the last value repeating); a sweep inside the backoff reports
  `waiting` and starts no container;
* after `maxAttempts` (5) attempts that never made progress the sweep gives
  up: the run is left alone (still reported as dangling) with a `reason`
  naming the crash loop, which `ralphctl status` prints as an
  `auto-resume: gave up after N attempts …` line and `--json` exposes as
  `autoResume`. Investigate, then delete the run dir's `auto-resume.json`
  to re-arm auto-recovery (or `ralphctl resume <id>` by hand);
* progress resets the counter: if the run's `iterationsUsed` advanced since
  the recorded attempt, the next death is a new incident and is recovered
  immediately — a long-lived job is never refused recovery just because it
  was recovered a few times over its lifetime.

The sweep is idempotent and cheap (one registry scan plus one `docker
inspect` per run), so **the intended deployment is a periodic `ralphctl
doctor --fix` from cron or a systemd timer** — deliberately *not* a ralphd
daemon that runs or recovers jobs. (The one long-lived process `ralphctl` starts
on the host only delivers [run callbacks](#the-callback-process), while one is
registered; a `ralphctl` command that runs as a systemd unit takes a process it
started with it when the unit ends.)

```cron
* * * * * ralphctl doctor --fix >/dev/null 2>&1
```

```ini
# /etc/systemd/system/ralphd-doctor.service  (+ .timer, OnUnitActiveSec=60)
[Service]
Type=oneshot
ExecStart=/usr/local/bin/ralphctl doctor --fix
```

Designed as the first command an AI agent should run.

### `ralphctl ui [--port N] [--bind ADDR] [--allow-non-loopback-bind]`

Starts the local web hub server (PRD reqs 21-22) in the foreground: a
stdlib-only HTTP server (`http.server`/`urllib`; no `fastapi`/`uvicorn` on
this path, even though those are dependencies of the engine side of this
same package) that reads `~/.ralphd/runs/*` and proxies each run's *live*
container API when reachable. `--port` defaults to a free ephemeral port;
`--bind` defaults to `127.0.0.1`. Ctrl-C to stop.

Before the hub uses a live answer to a read (`/status`, `/tasks`, `/logs`, `/prd`, `/steering`), it compares the
`runId` of the engine's `GET /status` with the run asked for. On a difference (a dead run's port taken by another
run's engine) it serves the run directory, as when the API does not answer. An answer without a `runId`, a
`/status` that fails while the read is answered, and an equal run id are used; so an engine of another installation
that runs the **same run id** cannot be told apart. The run list only tests whether the port accepts a connection.

**Correlation id.** Every request the hub makes to a run's engine for one of
its callers, the `runId` comparison above and the teardown of a delete
included, carries that caller's `X-Ralphd-Correlation-Id` header, and none
when the caller sent none. The engine judges the value: a proxied request with
a bad one is refused there as any request is
([request headers](api.md#request-headers)). `DELETE /api/runs/<id>` refuses a
bad one itself, with `400`, before any teardown.

**The hub has no authentication of its own** (PRD requirement H, operator
ruling 4 -- no hub-level auth token, no new secret) and it publishes seven
mutating routes: `DELETE /api/runs/<id>` (deletes a run), `POST
/api/runs/<id>/steer` (steers a run), `POST /api/runs/<id>/retry` (retries
a degraded run now), (task 013, v0.23 requirement A.2, #224) `POST
/api/runs/<id>/rule` (records an operator ruling), (v0.36 requirement C.2) `POST
/api/runs/<id>/answer` (answers a run awaiting input -- the SAME route
`ralphctl answer` calls) and (task 006) `POST
/api/runs/<id>/unpause` (unpauses a run -- the SAME `/resume` route
`ralphctl unpause` calls, so there is no second unpause mechanism) and
(#292) `POST /api/runs/<id>/tasks/<task>/undefer` (releases a deferred
task now -- the SAME route `ralphctl undefer` calls).
`--bind` accepting any
address with no warning would let `--bind 0.0.0.0` publish all of those to
the LAN silently, so **`ralphctl ui` refuses a non-loopback `--bind`**
(anything outside `127.0.0.0/8`/`::1`/`localhost`) **unless
`--allow-non-loopback-bind` is also passed** -- the refusal names the
address and the flag and exits non-zero without starting the server. A
loopback bind is unaffected and needs no flag. On every successful start
-- loopback, or non-loopback with the opt-in flag -- **the startup line
names every mutating route and states that the hub has no authentication
of its own**, e.g.:

```
ralphctl: serving hub at http://127.0.0.1:PORT (registry: ~/.ralphd) --
mutating routes published: DELETE /api/runs/<id> (delete a run), POST
/api/runs/<id>/steer (steer a run), POST /api/runs/<id>/retry (retry a
degraded run now), POST /api/runs/<id>/rule (record an operator ruling),
POST /api/runs/<id>/answer (answer a run awaiting input), POST
/api/runs/<id>/unpause (unpause a run), POST
/api/runs/<id>/tasks/<task>/undefer (release a deferred task now) --
the hub has no authentication of its own
```

**Behind a reverse proxy, under a path prefix.** The hub can be mounted at a
sub-path of another origin — `tailscale serve --bg --set-path=/ralph
http://127.0.0.1:8420` publishes it as `https://<host>.<tailnet>.ts.net/ralph`
— and needs no configuration to do it. Such a proxy strips the prefix before
proxying (the server sees `/api/runs` for a request to `/ralph/api/runs`) and
forwards no header naming it, so nothing server-side could know the prefix
even in principle: `index.html` therefore loads its two assets relatively, and
`app.js` recovers the prefix from `document.currentScript.src` (`HUB_MOUNT`)
and prepends it to every request it makes. At the root the prefix is `""` and
every request is byte-identical to an unproxied one.

One constraint the client cannot lift: **the URL must end in a slash.**
`https://host/ralph/` works; `https://host/ralph` makes the browser resolve
`app.js` and `style.css` against `/`, so neither loads and there is no client
left to correct anything. Link the trailing-slash form.
`tests/component/hub/test_hub_path_prefix.py` holds both halves, and
`tests/e2e/test_hub_path_prefix_browser.py` drives a real Chromium
against a real prefix-stripping proxy.

Every response — the static bundle, every JSON route below and the raw
artifact byte route — carries a `Content-Security-Policy` header (task 024,
issue #54; constant `ui_server.HUB_CSP`), sent from the two shared response
helpers (`_send_json`/`_send_bytes`) so no route can forget it:
`default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self';
connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors
'none'`. No `'unsafe-inline'`/`'unsafe-eval'` anywhere — the static bundle
has no inline `<script>`, no `onclick="..."` attribute and no inline
`style="..."` attribute or `<style>` block, so the tight policy costs the
hub nothing. The point is the same one `X-Content-Type-Options: nosniff`
serves on the raw artifact route below: a file an agent inside the job
container wrote (an artifact, a note, a PRD, a reflection report) is served
back to a browser at the operator's own origin, and this is the barrier
that stops one of those files turning into script that acts against that
origin.

JSON endpoints served under `/api/`. Under `/api/runs/<id>`, a run id that is
`.`, `..` or holds a separator, as written or percent-encoded, is an unknown
run (`404`). The hub follows no link below a run directory: a linked file, or a
linked iteration directory, answers as an absent one does.

- `GET /api/version` — the hub's OWN package version (task 033, requirement
  G.1): `{"version": "<ralphd.__version__>"}`. Read straight from the
  `ralphd` package the hub process is running, never a literal duplicated
  into the route or the static bundle — `app.js` fetches this once on page
  load and renders it in the page header (`#hub-version`, beside the clock).
  This is a DIFFERENT number from `Handler.server_version` (`"ralphctl-ui/1"`,
  the wire-protocol tag sent on every response's `Server` header, unchanged
  by this task): one says which package is running the hub, the other says
  which wire shape it speaks.
- `GET /api/runs` — run list (PRD req 21): `{"runs": [{runId, state,
  verdict, phase, pauseReason, pauseMarker, escalationUndelivered,
  escalationUndeliveredMarker, exhaustedBudget, stateDisplay, approach,
  maxApproaches, approachDisplay, iterationsUsed, iterationsBudget, startedAt,
  costDisplay, costUSD, containerGone, endpointReason, tasksTotal,
  tasksCompleted, tasksInProgress, tasksValidationFailed, tasksFailed,
  tasksFailedValidationExhausted, tasksFailedRequirementUnmet, tasksBlocked,
  tasksValidated, tasksAwaitingValidation, taskEffectiveTier, tasksDisplay,
  tasksSummary, tasksTrouble, tasksColumn, tasksStale, tasksSource, deletable,
  deleteRefusal}, ...]}`, read straight from every
  `runs/*/status.json` (no
  live proxy calls, so listing stays cheap regardless of how many runs are
  dead). `containerGone` (task 024) is `true` only for a run whose recorded
  state is non-terminal (`starting`, `running`, `paused`, `awaiting_input`,
  `finishing`, `exhausted`, or the state in which 0.35 left a run held at its
  deadline, `SPEC.md` §5.2) and that has a usable [endpoint
  record](#the-endpoint-record) whose address does not accept a connection —
  i.e. the container appears gone and no terminal state is recorded. Only those runs
  are probed, with a concurrent TCP connect
  (~0.3s worst case for the whole sweep, no docker CLI involved); a terminal
  run is unreachable by design and always reports `false`. `endpointReason` is
  `missing`, `invalid` or `stale` for a non-terminal run without a usable
  [endpoint record](#the-endpoint-record), else `null`. Such a run is not
  probed and its `containerGone` is `false`. Task 008 (issue
  #16) adds `approachDisplay` — the counter rendered as `2/3` by the one shared
  formatter `ralphctl runs`/`status` print through
  (`ralphd.engine.state.format_approach`) — next to (never replacing) the raw
  `approach`/`maxApproaches` numbers the hub sorts the APPROACH column on.
  Either raw number may be `null`: no `maxApproaches` renders a bare `2`
  rather than borrowing this host's configured limit, and no `approach` at all
  renders an empty string rather than `/3`.
  Task 013 (issue #21) adds the task-progress fields, from **one local read of
  that run's `tasks.json` per row** through the engine's hardened reader
  (`read_tasks_doc(..., persist=False)`) and `task_counts` — still no live
  proxy call, so a finished run whose container is gone reports its progress
  exactly like a live one. `tasksTotal`/`tasksCompleted`/`tasksInProgress`/
  `tasksValidationFailed` are the raw counts (what the hub sorts on), joined by
  task 025's `tasksFailed`/`tasksFailedValidationExhausted`/
  `tasksFailedRequirementUnmet` (issue #33: the two meanings of `failed`, raw,
  with the kind counts summing to `tasksFailed`);
  `tasksDisplay` is the rendered `5/7`, `tasksSummary` is the same sentence
  `ralphctl status` prints (`5/7 completed (1 in-progress, 1
  validation-failed)`) and `tasksTrouble` is the list of trouble flags
  (`["1 failed (requirement-unmet)", "1 validation-failed", "1 in-progress"]`)
  worded by that same renderer
  (`ralphd.engine.state.format_task_counts`/`format_task_fraction`/
  `format_task_trouble`) — one vocabulary for CLI and hub. A run with no plan
  (none written yet, an empty plan, or a `tasks.json` that will not parse and
  has no last-good payload) gets an **empty** `tasksDisplay`/`tasksSummary`
  rather than `0/0`: there is no denominator anybody stated. `tasksStale`/
  `tasksSource` are the same two fields documented in docs/api.md, so a row
  served from the last-good plan keeps its fraction and says where it came
  from instead of blinking blank for a poll cycle.
  Task 015 (issue #21) moved the whole field set into one builder,
  `TasksRead.row_fields`, shared with `ralphctl runs` — which is why the rows
  also carry `tasksColumn`, the same cell flattened to one string for a
  terminal (`5/7 ⚠ stale`). The hub composes its own cell from the parts
  instead (styled spans), but neither surface can word the counts differently:
  there is exactly one place a run-list row is built.
  Task 031 (issue #19) adds `deletable` and `deleteRefusal`: whether
  `DELETE /api/runs/<id>` (below) would delete this run, and — when it would
  not — the very sentence that endpoint answers with. Both are computed from
  the same gate over the same on-disk `status.json` the endpoint reads, so the
  hub's delete button is enabled exactly when clicking it works, and a
  disabled one shows the endpoint's own reason instead of a second wording
  invented in the browser. `deleteRefusal` is `null` exactly when `deletable`
  is `true`; a forged `deletable` in somebody's `status.json` is ignored (the
  row is built from the gate, like `approachDisplay`).
- `GET /api/runs/<id>` — run detail: `{runId, live, undeferAvailable,
  containerGone, endpointReason, deletable, deleteRefusal, status,
  parkedQuestion, tasks, iterations, currentIteration}`. On a run with spend caps `status` also carries `spendCaps` (the entries `GET /status` serves, derived from `job.yaml` and `status.json` when no engine answers) and `spendBars` (one `{hat, kind, level, label, cap, spend, percent, notional, text}` per cap, a capped provider's bars carrying `kind: provider`, which the hub draws as one bar each; notional spend is marked); neither key is present on a run with no caps. `status`/`tasks` are proxied live from the run's
  container API (`GET /status`/`GET /tasks`) when the address of its [endpoint
  record](#the-endpoint-record) answers; otherwise falls back to the on-disk
  `status.json`/`tasks.json` snapshot with `live: false` — a dead run never
  produces an error, just stale-but-valid data. `containerGone` is the same
  condition as in the run list, decided here by the real proxy call (`GET
  /status`, where an answer that names another run counts as none) rather
  than a port probe, and `endpointReason` is the run list's. `iterations` is always read from disk
  (`iterations/*/meta.json`). `404` for an unknown run id. Task 007 (v0.26,
  #269) adds `parkedQuestion` — `null`/absent unless the run's `state` is `awaiting_input` (a ruling never answers a park; `ralphctl answer` does); built entirely on disk (`ralphd.engine.state.parked_question`, off
  the most recent matching `operator_escalation` event NOT YET ANSWERED by a
  later resume with no fresher matching escalation since, in `events.jsonl`
  plus the on-disk structured findings sidecar), never a second live-only
  path -- that answered-since check (cure task cure-01-02-4) is what keeps
  a later park with no fresh `operator_escalation` of its own (the
  commit-secret park, `pauseReason: commit_secret`, whose record is its
  `commit_secret_scan` event) from resurrecting an already-answered gate's
  stale question.
  Carries `reason`, `approach`/`maxApproaches`/`approachOfMax`, `parkedAt`,
  `replanAvailable` (present only for review's findings park),
  `blockingCount`/`residualCount`, one `findings` entry per finding —
  every blocking finding (`id: "F<n>"`, the escalation's own numbering)
  followed by every residual finding off the sidecar (`id: "R<n>"`), each
  `{id, severity, clause, evidence, cured_when, invalidates}` with the whole
  evidence — and
  `consequence` — `taskIdsValidatedToPending`, `insertCount`,
  `costSpentThisApproach`, `tokensSpentThisApproach` (and, on a run of an
  older engine, `nextStepIfUnanswered`). Task 011 (v0.27 requirement C.4,
  #275), extended
  by cure task cure-01-05 and widened once more by task 003 (this wave):
  the preview itself says what the engine will do, `insertCount: 0`/
  `taskIdsValidatedToPending: []` whenever a cure pass would otherwise
  show but no cure pass will actually run — the current approach's cure
  rounds (`cure_pass_ceiling` plus its `--cure-passes` top-ups, shared by
  review and the peer gate) are spent, OR (task 003) the findings were
  never curable at all (mixed, all-incurable, a criteria-tamper finding) —
  the zeroing applies to EVERY shape that earns no cure pass. A same-set or
  superset (no-progress) rejection is not such a shape: while the approach
  has rounds left it spends one and cures. The run-detail `ETag` below moves whenever
  `events.jsonl` gains a new escalation, so a fresh one is never served under
  an unchanged tag. Task 008 (v0.26, #269) renders this field as a full-width
  **parked panel** at the top of `#/run/<id>` -- every field above, plus each
  finding expandable to its evidence/`cured_when`/`invalidates` (the evidence
  scrolls rather than truncating) -- absent when `parkedQuestion` is
  `null`/absent, with the Steer/Rule sections staying their own sections
  below it. cure-01-01-5 places the findings list in a LEFT column and the
  answer box/actions in a RIGHT column at desktop widths (stacked
  vertically, findings first, on a narrower viewport), and the poll loop
  never rebuilds the panel over an UNRELATED move of the run-detail `ETag`
  (an unrelated event, another iteration's write) -- only when
  `parkedQuestion` itself actually differs, so an operator's in-progress
  draft name/ruling text survives an unrelated refresh untouched, while a
  genuinely new question (a re-park, or the pause getting
  answered/resumed) always gets a fresh, empty box. The panel carries its
  own answer box beside the findings: an
  editable ruling textarea (`#parked-rule-text`, where `Enter` is a
  newline and each finding's waive checkbox adds or removes only its own
  line -- located by its own line boundaries, so a waive line's text
  embedded inside an unrelated operator sentence is never mistaken for
  it -- sending nothing, byte-identical on a check-then-uncheck round trip
  whatever the prose's own trailing-newline shape, including a hand edit
  typed directly into the textarea between two toggles (cure-01-01-6),
  and checking several findings then unchecking them in either order,
  which always restores the exact original bytes once every composed
  waiver is gone and keeps every still-active one on its own removable
  line throughout (cure-01-01-7)), a name field (`#parked-rule-name`) and the answer
  actions -- *Answer: cure now* posts the cure rounds field (default 1), the
  ticked waive ids and the textarea body byte-identical as the note (with the
  name when set) to `POST /api/runs/<id>/answer`; *Answer: next approach*
  posts `cureRounds: 0` and is greyed out when no approach is left, where
  *Answer: grant approaches and replan* takes its place; there is no resume
  without a ruling. The runs list's `\u23F8 parked for input` marker links straight
  to it. See SPEC.md §11.3 for the full shape. Task 048 (issue
  #4) adds `startedAtLocal`/`endedAtLocal`/`updatedAtLocal` strings next to
  (never replacing) the ISO `startedAt`/`endedAt`/`updatedAt` fields of both
  `status` and each iteration: absolute local-time renderings produced by the
  one shared server-side formatter (`ralphd.engine.state.format_local_time`),
  which is what the iteration timeline and the summary card display. "Local"
  is the *hub host's* timezone (the offset is included), and clients keep the
  raw ISO values for sorting and machine use. Task 004 (#15): the on-disk
  `tasks` snapshot is read through the engine's hardened reader
  (`read_tasks_doc(..., persist=False)` — the hub is a read-only viewer of
  another process's run dir and never writes a last-good cache into it), so a
  poll that finds the `tasks.json` view unparseable (a run dir from before
  the engine owned the plan, a hand edit, a damaged disk -- the engine's own
  refresh is an atomic replace) serves the last plan that parsed, carrying the same `tasksStale`/`tasksSource` fields
  documented in docs/api.md instead of an empty table. A live answer is passed
  through verbatim, flags included (a pre-0.6 engine sends none, and the hub
  does not invent `tasksStale: false` on its behalf). Task 005 (#15) adds the
  two *display* strings the browser shows for such a read: `tasksLabel` (the
  short badge, `stale`) and `tasksNotice` (the full sentence), rendered
  server-side from the engine's single copy of that wording
  (`ralphd.engine.state.tasks_read_notice` / `TASKS_STALE_LABEL`), exactly
  like `usage.costDisplay` and `startedAtLocal` — `app.js` never re-spells
  engine vocabulary. Both keys are present only when the read really was
  stale (and are stripped if the plan file forged them), so their absence
  means "nothing to warn about", never "an old hub". Task 025 (#33) adds
  `tasks.taskFailureKinds` — `{task id: kind}` for the failed tasks of that
  plan — re-derived here from the payload's own task list by the engine's
  `task_failure_kinds`, whichever side served it, so a live pre-v0.7 engine's
  answer and a forged key in `tasks.json` are both replaced by the derived
  truth (and the key is absent when nothing failed, exactly as `GET /tasks`
  omits it). Task 008 (#16) adds
  `status.approachDisplay` the same way (see `GET /api/runs` above); it is
  always recomputed from the payload's own `approach`/`maxApproaches`, so a
  status doc carrying a forged `approachDisplay` cannot claim a ladder
  position its counter fields do not support, and a live pre-v0.6 engine's
  answer (no `maxApproaches`) renders a bare `2`.
  Task 031 (#19) adds `deletable`/`deleteRefusal`, the same two fields the run
  list carries — deliberately **top level, not inside `status`**: they state a
  fact about the run's removability, not a rendering of the status doc, and
  `status` here may be a live payload from another process that must not be
  able to claim it. They are decided from the run dir's **recorded**
  `status.json` even while the card above shows a live proxied status, because
  that is what `DELETE /api/runs/<id>` gates on: a live answer claiming the
  job finished cannot unlock a button the endpoint would refuse.
- `GET /api/runs/<id>/logs?tail=N` — server-rendered log tail (task 014):
  the last `N` *rendered* lines (matching the `ralphctl logs` non-follow
  tail contract: `N` means N rendered lines, not N raw events, same as the
  `-N`/`--tail N` syntax below), rendered by the exact same
  `ralphd.cli.log_render` renderer `ralphctl logs` uses (plain text, no
  ANSI — `tty=False`). This is a **bounded indexed read** whenever a usable
  index covers it. The hub first reads the run's own per-iteration render
  indexes (`render_index.json`, via `ralphd.render_index.bounded_tail`)
  straight off disk, walking backward across as many earlier indexed
  iterations as `N` needs; the rendering and walk-back work is proportional
  to `N`, not to the run's history or to silent transcript, but each
  per-iteration `render_index.json` is read whole (`load_index` validates
  the whole document before trusting any of it), so the index-read cost is
  proportional to the number of raw transcript lines before the tail in
  every iteration the walk touches, silent lines included, at about 20
  bytes per raw line — not to `N` alone. A cheap `GET /logs?tail=1` probe of
  the live container API then only decides the `live` flag. When no usable
  index covers the request — a cold run with no index yet, or an index the
  witness refuses — an uncapped **correctness scan** takes over instead: it
  asks the live API for a bounded `GET /logs?tail=<bound>` (the on-disk
  merge with the same bound when the API is unreachable), re-asking with a
  growing bound until enough rendered lines exist. This fallback has no byte
  cap and, unlike the indexed path, can end up fetching and rendering the
  *entire* available transcript even for a small positive `tail` — the same
  outcome `tail=0` always produces — when enough of the transcript is silent
  or unindexable that no smaller bound yields the requested rendered-line
  count; the render is still exact either way. It caches an index it builds
  in the hub's own memory (never in the run dir) whenever that scan was
  expensive, so a second request against the same iteration with an
  unchanged transcript identity (the same inode, size, `mtime` and `ctime`)
  takes the bounded indexed read instead of repeating the scan; a same-size
  rewrite or replacement keeps the size but changes that identity, so it
  invalidates that iteration's entry and is rescanned. This
  cache is kept per iteration, not just for the newest one: when a tail
  spans several such cold iterations and only one of them later grows, is
  rewritten in place, or is replaced, only THAT iteration's own cache entry
  is invalidated and rescanned -- every other iteration the same tail needs,
  unchanged since its own last scan, is served from cache untouched, never
  rescanned merely because a different iteration in the same tail changed.
  `tail=0`
  is an explicit request for the *whole* transcript (`GET /logs`,
  unconditionally) — it is not the only path that can read all of it, since
  the cold-scan fallback above can reach the same result for a positive
  `tail` too. Returns `{"live": bool, "lines": ["<rendered line>", ...]}`
  — never an error. **A whole indexed tail call stays at or under 1,000,000
  bytes for the fixtures this is measured against (task 013, v0.27
  requirement D.1, #275)**, counting every byte it reads off any file — the
  transcript, `render_index.json` and any other side state — on the live and
  the on-disk surface, on the first and a repeated request, for PRD Q's
  canonical fixture and both of its silent-prelude depths, with the render
  still equal to the full renderer's last `N` lines; the bound is not stated
  for transcripts or histories beyond what that test measures. It holds
  just as well while the iteration this tail is served against is still
  RUNNING, between two of the live writer's own geometric publishes (task
  cure-01-01-4, v0.27 PRD D.1 and D.2/D.3 together, DoD 4,
  `tests/component/engine/test_d1_real_pirunner_active_iteration_reads_within_cap.py`,
  which drives the real engine subprocess, kept alive before its own
  EOF), and just as well at an arbitrary PREFIX of either named fixture --
  not only wherever a real subprocess happens to publish at
  (`tests/component/hub/test_live_logs_prefix_read_bound.py` and, for the
  remaining combinations of the cases named here,
  `test_live_logs_prefix_read_bound_other_combinations.py`: PRD Q's canonical
  fixture and both silent-prelude depths, each truncated one line short
  of its own full transcript and to 35%, 60%, 83% and 97% of its own raw
  line count, on both surfaces, first and a repeated request, once
  against the live writer's own published index for that exact prefix
  and once against a fresh from-scratch rebuild of it, each both with no
  `collapse_index.json` and with a finished iteration's
  `collapse_index.json` left on disk stale for the prefix -- the engine's
  `/logs` handler then resolves its cut's collapse seed off the validated
  render index instead of scanning every transcript byte before the
  cut): `render_index.py`'s live writer appends a small extra shard to a
  side file every `LIVE_FLUSH_EVERY_LINES` checkpoints in between its own
  much-rarer full republishes, so the two named silent-prelude depths --
  large enough to blow past this bound if the whole gap since the last
  full republish had to be scanned raw -- stay inside it instead.
  `render_index.json` is read whole on every call, so the index-read cost is
  proportional to the number of raw transcript lines before the tail, silent
  lines included, not to `N` — the file is therefore stored compactly: each
  distinct render state once, the per-line
  checkpoints as parallel integer arrays (about 20 bytes per raw transcript
  line; see SPEC.md section 11.4). When the run's API isn't reachable (task 039: its
  container died, or the run finished long ago) `live` is `false` and the
  lines come from the **on-disk transcript merge** instead
  (`ralphd.log_merge.merged_lines` — the very same merge the engine serves
  from inside the container, so the rendering is identical), which means a
  dead run's log is still readable in the hub; only *following* needs a
  live container. `app.js` labels such a tail as `(on-disk snapshot — the
  run's API is not reachable, not following)`, in the same wording style as
  the detail card's `live: no (on-disk snapshot)` row. When there is no
  transcript at all (an empty `iterations/` dir), `lines` is the single
  line `(no transcript yet)` — the same wording `ralphctl logs` prints,
  from the same constant (`ralphd.log_merge.NO_TRANSCRIPT`, task 041) —
  never `[]`. The static hub bundle's `app.js` just displays these
  lines (one per DOM element, via `textContent`); it does not reimplement
  any event-to-text rendering rules of its own, so it always renders
  identically to `ralphctl logs` (including collapsing a many-delta
  thinking block to exactly one `[thinking…]` line, the defect this task
  fixed — the pre-014 client-side renderer appended one element per
  `thinking_delta` event with no dedup).
- `GET /api/runs/<id>/prd` — the run's PRD for the hub's PRD dialog (task
  056, issue #1): `{"live": bool, "text": "<markdown>"}`. Proxies the run's
  live `GET /prd` and, when that API doesn't answer, falls back to reading
  the run dir on disk — the same live-first/on-disk shape as the log tail
  above, so a finished or killed run's PRD stays readable in the hub. Which
  file counts as "the PRD" (`composite-prd.md` when the engine composed one,
  else `prd.md`) is decided by the single shared helper
  `ralphd.engine.state.prd_path`, the same one the engine route uses, so the
  live and on-disk answers can never disagree. A run dir with no PRD at all
  answers with the single line `(no PRD recorded)` (constant
  `ui_server.NO_PRD`) rather than an empty string, and `404` for an unknown
  run id.
- `GET /api/runs/<id>/steering` — the run's steering history, for the hub's
  steering panel (task 016, issue #17): `{"live": bool, "entries": [...],
  "notice": ""}`. Each entry is one `steering/NNN-<slug>.md` message with
  `file`, `seq`, `name`, `ts` (arrival time), `state`
  (`pending`/`outstanding`/`applied` — task 007, #122), `consumed`,
  `bytes`/`hasBody` and `body` — the exact shape the engine's own
  `GET /steering` returns (docs/api.md), because both sides read it with the
  same helper, `ralphd.engine.state.steering_entries` — plus `tsLocal`, that
  arrival time rendered server-side by the shared
  `ralphd.engine.state.format_local_time` (task 017, exactly like
  `startedAtLocal` on the detail payload; recomputed from `ts`, and absent
  when there is no `ts` to render). Live-first with an
  **on-disk fallback**, the same shape as the log tail and the PRD above: the
  running job's API is asked first (it is the process that decides when an
  entry becomes *applied*), and when it does not answer, `<run>/steering/` is
  read straight off disk with `live: false`, so a finished or killed run's
  steering history stays readable. An old engine that answers with only
  `file`/`consumed` still wins on applied-ness, and the missing name,
  timestamp and body are filled in from the run dir rather than served empty
  (nothing is invented for a file the hub cannot see). A run nobody steered
  answers `entries: []` with `notice` set to `(no steering messages)`
  (constant `ui_server.NO_STEERING`, wording server-side like `NO_PRD`);
  `404` for an unknown run id.
- `GET /api/runs/<id>/documents` and `GET /api/runs/<id>/documents/<name>` —
  the run's **state documents** for the hub's document panel and its dialogs
  (task 022, issue #18.2): the same shaping `ralphctl docs` prints from
  (`ralphd.engine.state.run_documents`/`run_document`). The listing answers
  `{runId, documents: [...], notice}` with one entry per *known* document
  (`notes`, `findings`, `composite-prd`, `job`) whether or not this run wrote
  it — `key`, `name`, `where` (`run` or `config`), `title`, `path`,
  `available`, `exists`, `bytes` and `sizeDisplay`, the byte count or the one
  absence wording (`(not written)`/`(unreadable)`) rendered server-side by
  `state.format_run_document_size`, so app.js words nothing. `notice` is
  `(no state documents on disk)` (constant `ui_server.NO_DOCUMENTS`, the
  `NO_PRD`/`NO_STEERING` discipline) when a run wrote none of them, else `""`.
  The listing carries **no bodies**: the panel only needs labels and a 4s poll
  must not ship the whole run's prose. `GET .../documents/<name>` (key or file
  name, e.g. `notes` or `notes.md`, case-insensitively) adds `body`,
  `redacted`, `summaryLines` and `text` — the complete dialog body, i.e. the
  header block + `--- <file> ---` + the body, exactly what `ralphctl docs <run>
  <name>` prints. `job.yaml` arrives **already redacted** (masked by key name
  and scrubbed by value, `engine.redact.redact_job_yaml`): there is no raw back
  door, so the dialog is as safe to screenshot as `ralphctl docs` output is to
  paste. Like the iteration endpoint above these are **on-disk only, with no
  `live` flag**: these files are written into the run dir and the job config
  dir by the agent, the engine and `start` itself, so there is nothing to fall
  back *from*. A document this run never wrote is not an error — its `text` is
  the `(not written)` wording. `404` for an unknown run id or a name that
  matches no known document.
- `GET /api/runs/<id>/artifacts-summary` — the run page's **Artifacts**
  section: `{runId, count, capped, aliases, notice}`, the bounded file count
  (a walk that stops at 5000 files; links are not counted) and the well-known
  artifacts that exist. `notice` is `(no artifacts)` when the listing is empty.
  It opens no file, and it is the only artifact call the run-detail poll makes;
  the section's "Browse artifacts" button opens a modal over the listing below
  (directory navigation, a name search backed by `q`, paging, a preview pane
  and a download link per file; an html file previews in an `<iframe sandbox>`
  with no `allow-scripts` and no `allow-same-origin`, and a markdown file
  renders as an allowlisted DOM built by the page's own renderer, never as
  injected HTML: relative links open the target artifact, relative images load
  through the raw route, and raw HTML, other schemes and paths outside the
  artifacts root show as text; see SPEC.md §12 "Markdown previews"; a
  `.json` file renders as a coloured token tree and a `.jsonl` file one tree
  per line, staying raw when truncated, over 256 KiB or invalid; see "JSON
  previews"; a rendered/raw toggle, remembered in the browser's
  `localStorage`, switches either preview, and the PRD, markdown state-document
  and reflection-report dialogs, to the plain text; `job.yaml` is always plain
  text; see "Rendered/raw toggle").
- `GET /api/runs/<id>/artifacts?offset=&limit=&q=&dir=&top=` and `GET
  /api/runs/<id>/artifacts/<path>` — what the job left behind in `artifacts/`,
  for the hub's **Artifacts** panel and its dialogs (issue #18.3, #294). The
  listing is one page, `{runId, total, offset, limit, entries, notice}`
  (`ralphd.engine.state.artifact_listing`): `limit` defaults to 200 and is
  clamped to 1000, and each entry has `path` (relative to `artifacts/`, and
  what you pass back in the URL), `name`, `size`, `mtime`, `key` (the
  well-known name — `report`, `suggestions`, `reflect-failed` — or `null`),
  `title`, `sizeDisplay` and a `kind` derived from the extension alone
  (`image`, `markdown`, `json`, `html`, `text`, else `binary`). `q` is a
  case-insensitive substring match on the relative path; `dir` lists one
  directory's direct children, subdirectories first as entries of kind `dir`
  carrying `fileCount` (`top=1` is the same one-level view of the artifacts
  root). The listing stats files and never opens one, so a poll never ships or
  sniffs a body. `notice` is `(no artifacts)` —
  `state.NO_ARTIFACTS`, the line `ralphctl artifacts <run> ls` prints — for a
  run that produced nothing, else `""`. A link is an entry of kind `link` with
  `size` and `mtime` `null`, `sizeDisplay` `(link)` and no target; when
  `artifacts/` itself is a link, the listing is that one entry, named
  `artifacts`. `GET .../artifacts/<path>` is the text view: it reads at most `state.ARTIFACT_PREVIEW_MAX_BYTES` (1 MiB) and adds
  `content` (the text), `truncated` (`true` when the file is larger; `bytes` is
  always the full size), `summaryLines` and `text` — the dialog body, what
  `ralphctl artifacts <run> show <name>` prints. A file no preview handles
  (binary, image) answers its sniffed `kind` and size and no `content`. The
  path may be a well-known key (`report`), a path relative to `artifacts/`, or
  that path with the directory (`artifacts/reflection/report.md`), spelled
  either as one percent-encoded segment or with real slashes. Resolution *and*
  the traversal guard are the single `state.artifact_relpath` — an absolute
  path, a `..` segment (also `%2e%2e`) or a NUL is not an artifact and gets a
  `404` on the listing's `dir`, the text view and the download route alike,
  never a file from elsewhere on the host. On-disk only, with no `live` flag
  (the agent writes these files into a directory this host holds); a binary
  artifact answers with the `(binary file …)` wording, and one that is no
  longer there with `(not written)` rather than a `404`. A link, or a path
  behind one, answers like a file that is not there, with `kind` `link`,
  `bytes` `null` and `(a symbolic link: not followed)` as its body. `404` for an unknown
  run id or a name that cannot address an artifact at all.
- `GET /api/runs/<id>/artifacts-download/<path...>` — the whole file, of any
  size or kind, streamed as `Content-Disposition: attachment` with
  `Content-Type: application/octet-stream` and `X-Content-Type-Options:
  nosniff`. The name goes through `state.artifact_relpath` (via
  `state.artifact_download`), like every artifact route; a refused name, a
  missing file, a link or an unknown run id is a `404`, and for a link the
  answer says that it is one.
- `GET /api/runs/<id>/artifacts-raw/<path>` — the raw byte route (task 023,
  issue #54) an `<img src>` can point at directly, since a dialog cannot embed
  an image from a JSON endpoint. Same name shape as `artifacts` above (one
  percent-encoded segment, or several real ones) and the SAME single
  resolver, `state.artifact_relpath` — no second, looser path check lives on
  this route (`state.artifact_raw` does the resolving; a test asserts it is
  the only one). The `Content-Type` is **never guessed from the URL or
  filename** (no `mimetypes.guess_type`): only a file whose sniffed magic
  bytes are a previewable image (`state.ARTIFACT_KIND_IMAGE`, task 022) *and*
  whose size is at or under `state.ARTIFACT_INLINE_MAX_BYTES` is ever answered
  with its real bytes and a `Content-Type` drawn from `state.
  ARTIFACT_IMAGE_MIME_TYPES` (`image/png`/`image/jpeg`/`image/gif`/
  `image/webp`); every answer carries `X-Content-Type-Options: nosniff`.
  Anything else — text, opaque binary, a name that was never written, or an
  image over the size cap — answers `200` with today's `pull` wording
  (`state.ARTIFACT_BINARY`, or `state.ARTIFACT_LINK` for a link) as plain
  text instead of a stream of bytes a browser cannot make sense of; only a name `state.artifact_relpath` refuses
  outright (traversal, an absolute path) or an unknown run id gets a `404`.
- `GET /api/runs/<id>/approaches` and `GET /api/runs/<id>/approaches/<n>` —
  the run's **archived approach history** for the hub's approach-history panel
  and dialogs (task 020, issue #24): the same reader `ralphctl tasks <run>
  --approach N|--all` (task 019) uses
  (`ralphd.engine.state.archived_approaches_list`/`archived_approach_view`),
  never a second resolver, so the CLI and the hub can never list a different
  set of archived approaches or disagree about one's counts. The listing
  answers `{runId, approaches: [{approach, counts, summary, tasksStale,
  tasksSource}, ...]}`, one entry per approach `LoopSupervisor._archive_approach`
  (`engine/loop.py`) copied into `approaches/NN/` before starting the next one
  — `counts`/`summary` are that approach's **own** archived `tasks.json`, read
  through the same hardened reader (`read_tasks_doc(..., persist=False)`) every
  other tasks surface uses, never recomputed from the live plan. A run still on
  its first approach (nothing archived yet) answers `{runId, approaches: []}`
  rather than an error. `GET .../approaches/<n>` answers `{runId, approach,
  tasks, notice, notes, findings}`: `tasks` is that approach's task table —
  `TasksRead.payload`, byte-for-byte what `GET /tasks` and `ralphctl tasks
  --approach --json` serve for a live plan, including `taskFailureKinds` (issue
  #33) — and `notes`/`findings` are that approach's frozen `notes.md`/
  `review-findings.md`, shaped exactly like the document dialog's entries
  (task 022: `exists`, `bytes`, `sizeDisplay`, `body`, `text`) since
  `_archive_approach` never copies `composite-prd.md`/`job.yaml`, so those two
  keys are simply not part of this view. A document an approach never wrote
  (e.g. a first approach that left no findings) is not an error — its `text`
  is the `(not written)` wording, same as the live document dialogs. On-disk
  only, with no `live` flag, like the document/artifact/fault endpoints above:
  these files are the engine's own copies, written before the archived
  approach is ever superseded, so a dead run's history reads exactly like a
  live one's. `404` for an unknown run id, a non-numeric approach segment, or
  an approach number that was never archived.
- `GET /api/runs/<id>/fault` — why this run is (or last was) in trouble, for
  the hub's fault dialog behind the failure / infra-wait badge (task 026, issue
  #18.4). Byte-for-byte the document `ralphctl fault <run> --json` prints: the
  shared join `ralphd.engine.state.fault_explanation` produces (`hasFault`,
  `faultClass`, `reason`, `signature`/`signatureDisplay`, `ladder`, `budget`,
  `health`, `waiting`, `recovered`, `abortReason`, the failing iteration's own
  `iterationDetail`, `notices`, `summaryLines`) plus `runId` and `text` — the
  complete dialog body, i.e. exactly the block `ralphctl fault <run>` prints
  below its `run:` line. So the hub cannot explain a fault differently from the
  CLI. A run that never faulted is **not** an error: it answers `hasFault:
  false` with `(no fault recorded)` as its `text`, so the badge that opens the
  dialog never has to lie about having something to say. On-disk only, with no
  `live` flag (status.json, `events.jsonl` and the iteration metas are the
  engine's own writes), like the iteration/document/artifact endpoints above.
  `404` for an unknown run id.
- `GET /api/runs/<id>/cost` — what this run spent, per phase and per approach,
  for the hub's cost-breakdown dialog behind the usage card's cost cell (task
  028, issue #18.5). Byte-for-byte the document `ralphctl cost <run> --json`
  prints: the shared shaping `ralphd.engine.state.cost_breakdown` produces
  (`hasUsage`, `total`, the `byPhase`/`byApproach` lists, `costDisplay`/
  `costStatus`/`costSource`, `model`/`modelRaw`, `sources`, `notices`,
  `summaryLines`) plus `runId` and `text` — the complete dialog body, i.e.
  exactly the block `ralphctl cost <run>` prints below its `run:` line. So the
  hub cannot label money differently from the CLI, and `costDisplay` is the very
  string the card's cost cell already shows — opening the breakdown can never
  contradict the number that was clicked. A run that recorded no usage is **not**
  an error: it answers `hasUsage: false` with `(no usage recorded)` as its `text`.
  On-disk only, with no `live` flag (status.json is the engine's own atomic
  write), like the fault/iteration/document/artifact endpoints. `404` for an
  unknown run id.
- `GET /api/runs/<id>/router` — this run's own router calls (task 022, P,
  #80), for the hub's router panel behind a native `<details>`/`<summary>`
  disclosure: `{runId, routerCalls: [...]}`, byte-for-byte
  `state.router_call_entries` read straight off `artifacts/router/
  decisions.jsonl` — the very entries `ralphctl router <run> ls` prints,
  each carrying `chargesIteration: false` and `note` (`state.
  ROUTER_CALL_NOTE`) so the panel cannot present a router decision as a work
  iteration. On-disk only, like the fault/cost/iteration endpoints — a run
  whose container is gone still answers from `artifacts/router/`. A run that
  never reached a router-ambiguous state (every shipped run, today —
  `transitions.ROUTER_FALLBACK` is `{}` by design) answers `routerCalls: []`,
  which `app.js` renders as the same `state.NO_ROUTER_CALLS` sentence
  `ralphctl router` prints. `404` for an unknown run id.
- `GET /api/runs/<id>/iterations/<n>` — one iteration's whole story, in three
  distinctly LABELLED regions matching the on-disk layout (task 020, issue
  #18.1, restructured by #81): outcome (`meta.json`) FIRST, then input
  (`prompt.md`), then logs (`output.jsonl`) — the exact dict `ralphctl
  iteration` prints from (`ralphd.engine.state.iteration_detail` — `number`,
  `phase`, `approach`, `hasMeta`, `startedAt`/`endedAt` plus their `*Local`
  renderings, `durationS`/`durationDisplay`/`durationLabel`, `exitReason`,
  `tokensDisplay`, `costDisplay`/`costStatus`, `hasTranscript`/
  `transcriptBytes`, `hasPrompt`/`promptBytes` and everything else
  `meta.json` records) plus `runId`,
  `summaryLines` (the outcome region's body as labelled text lines, worded
  once by `state.iteration_summary_lines`), `outcomeText` (those same lines
  joined — exactly what `ralphctl iteration`'s outcome region prints, so a
  test can diff the two surfaces for zero drift), `promptText` (the input
  region's raw `prompt.md` body, `state.read_iteration_prompt` — the one
  wording for an iteration that never got one is `(no prompt.md recorded for
  this iteration)`), `log` (the transcript rendered by the same `log_render`
  pass the log tail above uses), `logsText` (that same transcript with its
  `--- log (N lines) ---` separator, as one string) and `text` — the complete
  dialog body, all three regions labelled and in outcome-first order
  (`state.iteration_detail_text`).
  So every string the browser shows was formatted in Python, and the hub
  cannot word an exit reason, duration or token count differently from
  `ralphctl iteration <run> <n>`.
  Unlike the log tail, the PRD and the steering history, this endpoint is
  **on-disk only and has no `live` flag**: `iterations/NNNN/meta.json`,
  `prompt.md` and the
  per-iteration transcript are the engine's own atomic writes into the run
  dir, so there is nothing better a live container could say and nothing to
  fall back *from* (the same reasoning as `ralphctl iteration`'s missing
  snapshot notice). `?log=0` omits the transcript — the `log`/`logsText` keys
  are then
  *absent*, never an empty list/string, exactly like `ralphctl iteration --no-log`.
  An iteration with no transcript answers with the single `(no transcript
  yet)` line, and an unknown run id, an unknown iteration number or a
  non-numeric one all answer `404` with a naming `error`.
- `POST /api/runs/<id>/steer` — body `{"message": ..., "name": ...}`.
  `now` absent or `false` forwards `{"message": ..., "name": ...}` to the
  run's live `POST /steering`, returning the API's own response (`202
  {"file": ...}`) on success. `now: true` is the hub's own "apply now"
  checkbox — the SAME mechanism `ralphctl steer --now`/`ralphctl
  interrupt` drive — and forwards only `{"message": ..., "name": ...}` to
  the run's live `POST /interrupt` instead, passing that route's own
  status code and body (including `target`) through unchanged: `200
  {"interrupted": true, "target": "iteration", ...}` when a running
  iteration was signalled, the same shape naming `"idle"` when nothing was
  running to signal, or the engine's own rejection (`409` once the job has
  already finished, `400`, `401`) with its own body, never wrapped. Either
  branch answers `503` with an `error` if the run's API is unreachable;
  `404` for an unknown run id.
- `POST /api/runs/<id>/retry` — the hub's "retry now" button (task 017):
  forwarded (empty body) to the run's live `POST /retry`, i.e. the same
  thing `ralphctl retry <run-id>` does — wake the pending infra backoff
  wait immediately and reset the outage-budget episode clock (docs/api.md).
  The engine's status code is passed **through**, notably its `409 not
  waiting on an infra fault` refusal, so the UI can say "nothing to wake"
  instead of reporting a generic failure; `503` (with an `error`) only when
  the run's API is unreachable; `404` for an unknown run id.
- `POST /api/runs/<id>/rule` — the run page's operator-ruling textarea (task
  013, v0.23 requirement A.2, #224): body `{"text": ..., "name": ...}`,
  forwarded to the run's live `POST /rule`. Returns the API's own response
  (`202 {"file": ...}`) on success; `503` with an `error`/`detail` if the
  run's API is unreachable or rejects it; `404` for an unknown run id. A
  distinct proxy from `/steer` above, landing in a distinct on-disk record
  (`rulings/`, never `steering/`) — never a variant of steering.
- `POST /api/runs/<id>/answer` — the parked panel's answer actions (v0.36
  requirement C.2): body `{"waive": [...], "cureRounds": K, "approaches": N,
  "note": ..., "name": ...}`, forwarded to the run's live `POST /answer` (the
  one writer `ralphctl answer` uses). Returns the API's own response (`200` with
  the outcome record) on success; the engine's own refusal (`409`/`422`, naming
  what does apply) is passed through; `503` if the run's API is unreachable;
  `404` for an unknown run id.
- `POST /api/runs/<id>/unpause` — the run page's "unpause" button (task
  006): forwarded (empty body) to the run's live `POST /resume` — the SAME
  engine route `ralphctl unpause <run-id>` calls, so there is no second
  unpause mechanism. Returns the API's own response (`200 {"resumed":
  true}` in the ordinary case) with its status code passed through
  unedited; `503` (with an `error`) only when the run's API is
  unreachable; `404` for an unknown run id.
- `POST /api/runs/<id>/tasks/<task>/undefer` — the **Undefer now** button
  (#292): forwarded (empty body) to the run's live `POST
  /tasks/<task>/undefer`, the SAME engine route `ralphctl undefer` calls,
  and never a host-side write. The engine's status and body pass through
  (its `404` unknown task, `409` job finished or task not deferred) so the
  button shows the server's own message. A `404` with the engine framework's
  bare `{"detail": "Not Found"}` body means the run's engine has no undefer
  route, so the hub answers it with a `detail` saying the run's engine
  (naming `engineVersion` from `status.json` when it is a well-formed version
  older than 0.31.0) predates undefer (0.31+) and to resume it on a newer
  image; `503` (with an `error`) only when
  the run's API is unreachable; `404` for an unknown run id. The button
  appears on a deferred task's task-table row and on its entry in the Current
  iteration panel's deferred list, only while the run's API answers (a
  run's on-disk snapshot offers none). A successful click reloads the open
  run-detail view at once rather than waiting for the next poll, even while
  that poll is backed off.
- `DELETE /api/runs/<id>` — delete a **finished** run's state (task 030, issue
  #19): exactly what `ralphctl rm <id> --force --yes` does, in one HTTP call —
  the leftover job container is stopped and removed, the run's labeled
  siblings are reaped, and the run dir and job config dir are deleted. Answers
  `200 {"removed": "<id>", "stoppedContainer": true|false}` (the shape
  `ralphctl rm --json` prints, because it is the same act: the hub calls the
  CLI's own removal sequence rather than a second one of its own).

  The gate is deliberately **stricter** than `rm --force`'s: the run's
  recorded `state` in status.json must be one of `succeeded`, `failed`,
  `aborted`. Anything else answers `409` with `{error, runId, state}` and
  touches **nothing at all** — not even a `docker inspect`:

  | recorded state | answer |
  | --- | --- |
  | `succeeded` / `failed` / `aborted` | deleted (`200`) |
  | `starting` / `running` | `409` "run is still active (state: …) — abort or stop it first" |
  | absent, unreadable or unrecognized | `409` "cannot establish that this run has finished …" |

  A run dir recording `running` whose container is already gone (a zombie) is
  therefore refused here even though `ralphctl rm --force` would delete it:
  the hub cannot tell a zombie from a live run whose port is merely filtered,
  and an unreachable API is not the same fact as a finished job. The refusal
  names the escape hatch (`ralphctl repair`, then `ralphctl rm --force`), so a
  browser is never the only way to make progress. An unknown run id — and any
  id that is not the plain name of a directory directly under
  `<registry>/runs/`, e.g. a percent-encoded `..` — answers `404`.

  Once the state gate passes, the job container is read the way `rm` reads it
  (v0.43 E.2, and it must pass the [owner check](#owner-check), else `409`
  naming the container): a container docker neither shows nor reports missing (an
  unreachable or refusing daemon) answers `409` "cannot tell whether this run's
  container exists …" with nothing deleted, and a container docker will not
  remove, or a docker proxy's socket directory that cannot be removed, answers
  `500` with the run kept. Callback registrations that cannot be removed
  change no answer: they are removed after the run, and what stays is said in the hub's log
  ([`rm`](#ralphctl-rm-run-id---force)).

  Which of the two answers a run would get is also *published*, as
  `deletable`/`deleteRefusal` on `GET /api/runs`' rows and on
  `GET /api/runs/<id>` (task 031, above), so the hub's delete button is
  enabled exactly when it works and a disabled one shows this endpoint's own
  refusal sentence.
- Any other path is served from the static hub bundle packaged in the
  wheel (`src/ralphd/cli/web/`: `index.html`, `app.js`, `style.css` — plain
  HTML/JS/CSS, no npm/node build step). A path that doesn't match a real
  file under `web/` falls back to `index.html` (SPA-style client-side
  routing via `location.hash`), so e.g. a raw browser refresh on a run's
  detail view still loads the app shell. If the bundle is somehow absent
  from the installed build, non-`/api` paths `404` with a plain-text
  "static hub bundle not installed in this build" message instead of
  crashing.

The bundle itself (open `http://<bind>:<port>/` in a browser):

- **Run list** (`#/`) — table of every run under the registry with state,
  verdict, phase, approach, task progress, iteration count and start time, auto-refreshed
  every 4s; click a run id to open its detail view. A run flagged
  `containerGone` gets a highlighted row (`tr.row-warning`) and a
  `⚠ container gone` marker next to its state pill, so a zombie never
  looks like a healthy `running` run in the list either.
  **Sorting** (task 054, issue #9): every column header is click-to-sort,
  clicking the active column reverses it, and the active column carries a
  `▲`/`▼` indicator (plus `aria-sort`). The default is **STARTED
  descending** — newest first, not the run-id alphabetical order the
  registry directory listing yields. Keys are the *raw payload values*, not
  the rendered cell text: `ITERATIONS` sorts numerically on
  `iterationsUsed` (not the `"17/250"` string), `STARTED` on the parsed
  instant (so ISO values with different UTC offsets order correctly), and
  `STATE`/`VERDICT` in lifecycle order (`starting → running → succeeded →
  failed → aborted`, and no-verdict → `unverified` → `verified`) rather than
  alphabetically. The chosen sort lives outside the DOM, so the 4s refresh
  rebuild preserves it. The **APPROACH** cell shows the server-rendered
  `approachDisplay` (`10/12`, a bare `2` with no recorded limit, empty for a
  run that never entered the ladder — task 008, issue #16), while the column
  still sorts on the raw `approach` number, so approach 10 never sorts as the
  string `"10/12"`.
  The **TASKS** cell (task 014, issue #21) shows the server-rendered
  `tasksDisplay` (`5/7`) plus the trouble flags from `tasksTrouble`
  (`⚠ 1 failed (requirement-unmet)`, `⚠ 1 validation-failed`,
  `⚠ 1 in-progress` — the same wording
  `ralphctl status` uses, including task 025's two meanings of `failed`), with
  the full sentence (`tasksSummary`) as the
  cell's hover title. A run with no plan on disk gets a **blank** cell, never
  `0/0`. The column sorts on the completion **ratio** `tasksCompleted /
  tasksTotal` — so `5/7` outranks `100/250`, which neither the rendered text
  nor the bare numerator would get right — and a plan-less run has no ratio at
  all, so it sorts **last ascending** rather than pretending to be 0% done.
  First click on the header is therefore *ascending* (least-complete first:
  the runs that still owe work).
  A trailing **delete** button per row (task 031, issue #19) removes a
  finished run without leaving the hub — see the delete affordance below. It
  is deliberately not a sortable column: it renders an action, not a value.
- **Run detail** (`#/run/<id>`) — summary card (state/verdict/phase/
  approach `n/m` (task 008, issue #16: the same `approachDisplay` string the
  run list and `ralphctl status` show)/iterations/live-vs-snapshot/duration), a usage/cost panel
  (total tokens+cost plus the `byPhase`/`byApproach` breakdowns from PRD
  req 19 when present; an unknown/partial cost shows the shared
  `unavailable` wording, computed server-side by `ui_server` and delivered
  as `usage.costDisplay` exactly like `startedAtLocal`, never re-derived
  from `costUSD` in the browser), a task table, an iteration timeline (number,
  phase, model, duration once ended — each row clickable, see below; newest
  first, collapsed to the 3 newest behind a `show all N iterations`
  disclosure), a **Current iteration** panel beside the log (the in-flight
  iteration's number, phase, model/harness, tier, task, elapsed vs.
  `iteration_timeout_s`, waits and deferrals — or why nothing is running —
  built server-side as `run_detail`'s `currentIteration`), a live log tail rendered with the
  *same* pretty rules as `ralphctl logs` (iteration boundaries, streamed
  text, compact tool one-liners, elided thinking, malformed-line
  markers — rendered **server-side** by the shared `ralphd.cli.log_render`
  module, see `GET /api/runs/<id>/logs` above: `app.js` prints the lines it
  is handed and reimplements none of those rules), and a steering form that `POST`s
  to `/api/runs/<id>/steer` and reports the created file name back, plus the
  **steering history** panel below it (task 017, issue #17, described below).
  A **view PRD** button (task 056, issue #1) opens the run's PRD in a modal
  `<dialog>` fed by `GET /api/runs/<id>/prd`, so it works for a dead run too
  (the dialog then says `(on-disk snapshot — the run's API is not
  reachable)`, the same wording style as the log tail's snapshot label). The
  PRD is inserted as **text nodes only** (`textContent`, never `innerHTML`
  — the task-014 rendering discipline): agent/operator-authored markdown is
  outside the page's trust boundary, and rendering it as HTML would both
  invite injection and mangle the `<`-heavy text the operator came to read.
  Only one dialog exists at a time; closing it removes it, so the 4s refresh
  behind it cannot accumulate copies.
  A **State documents** panel (task 022, issue #18.2) sits under the summary
  card and lists what `GET /api/runs/<id>/documents` reports: the worker's
  `notes.md`, the reviewer's `review-findings.md`, the `composite-prd.md` an
  approach restart wrote and the effective `job.yaml`. A document that exists
  is a `<button class="document-item" data-document="<key>">` (keyboard
  reachability and Enter/Space come from the platform) opening it in the same
  single `<dialog>`, showing the server's `text` as text nodes only — the very
  lines `ralphctl docs <run> <name>` prints, `job.yaml` included and redacted.
  A document this run never wrote is listed too, as a non-clickable
  `.document-absent` row carrying the server's `(not written)` wording: which
  documents exist is itself part of the answer, so absence is stated rather
  than hidden. The endpoint is on-disk, so the panel works for a run whose
  container is long gone — hence no snapshot label here either.
  An **Artifacts** panel (task 024, issue #18.3) follows it and lists what `GET
  /api/runs/<id>/artifacts` reports — every file under the run's `artifacts/`,
  the reflect phase's `reflection/report.md` and `reflection/suggestions.diff`
  above all, which until now could only be read by knowing the registry layout
  and `cat`-ing files on the host. Each row is a `<button class="artifact-item"
  data-artifact="<path>" data-artifact-key="<key>">` showing the well-known name
  (when the file has one), the path and the server's `sizeDisplay`, and opens the
  file in the same single `<dialog>` as the server's `text` — the very lines
  `ralphctl artifacts <run> show <name>` prints — again as text nodes only: a
  post-mortem report is agent-authored markdown and a suggestions diff is
  nothing but `<`, `>` and context lines. A binary artifact stays clickable and
  its dialog carries the server's `(binary file …)` wording, which is a better
  answer than an unexplained dead row; a run that left nothing behind gets the
  `(no artifacts)` notice instead of an empty panel. On-disk like the documents,
  so it works with the container long gone.
  Each row of the **task table** is clickable (and keyboard-reachable:
  `tabindex=0`, Enter/Space) and opens that task's detail in the same
  `<dialog>` (task 057, issue #2): its `status`, `priority` and `dependsOn`
  when set, its `successCriteria` — the text the task is actually judged
  against — and any `validationNotes`. The task record is already in the
  run-detail payload (`tasks`), so no extra request is made, and the same
  text-nodes-only discipline applies: criteria are agent-authored prose full
  of backticks, `<` and fenced snippets.
  Between status and title the table has a **tier** column (PRD v0.43 D.2): a
  pill with the task's effective tier, `normal → hard` when escalation moved it
  off the baseline, and a `ladder spent` marker (its title explains that the
  task already ran at the top tier and was still rejected) once
  `tierLadderExhausted` is set; a task with no `tier` reads `normal`. The words
  come from the server (the payload's `taskTierDisplay` map, the same on an archived
  approach's table); the page only places text nodes. Under 700px the column
  hides and the same pill shows inside the status cell, so the table never
  scrolls sideways. The task dialog lists `baseline tier:`, `effective tier:`
  and `tier ladder exhausted:`.
  A **failed** row carries a second pill naming which kind of failed it is
  (task 025, issue #33: `requirement-unmet` or `validation-exhausted`, also on
  the row as `data-failure-kind`), and its dialog's `status:` line reads
  `failed (validation-exhausted)` — the words
  `ralphctl tasks` prints for the same task. The kind comes from the payload's
  server-derived `taskFailureKinds` map, so the browser never re-implements the
  rule that reads a plan written before the label existed.
  When the task read was served from the last-good cache (task 005, #15) the
  table is preceded by a `#tasks-stale` line — a `stale` pill plus the
  `tasksNotice` sentence, `data-tasks-source` carrying `last-good` or
  `unreadable` — so rows that are true-but-old are never shown as current.
  The rows themselves stay put: a poll that finds the `tasks.json` view
  unparseable no longer blinks the table to `(no tasks)`, and an
  `unreadable` read (no last-good anywhere) shows the notice *instead of*
  `(no tasks)`, since that emptiness is ignorance rather than an empty plan.
  The **steering history** panel (task 017, issue #17) lists every message
  `GET /api/runs/<id>/steering` reports, oldest first, one `.steering-item`
  row each: a `pending`/`applied` pill (the fact the panel exists to state —
  a pending message is one the agent has *not* read yet), the operator's own
  `--name`, the arrival time as the server-formatted `tsLocal` string (the
  same `engine.state.format_local_time` `ralphctl status` uses, so "local"
  means the host running ralphd, not the browser's timezone) and the file
  name. Each row is clickable and keyboard-reachable (`tabindex=0`,
  Enter/Space) and opens that message's full text in the **same single
  `<dialog>`** the PRD and task dialogs use — text nodes only, since a
  steering message is operator prose from outside the page's trust boundary;
  the dialog's note line repeats the state and arrival time. Because the
  endpoint is live-first with an on-disk fallback, the panel works for a
  finished or killed run too, and then adds the `(on-disk snapshot — the
  run's API is not reachable)` label (both in the list and in the dialog). A
  run nobody steered shows `#steering-notice` with the server's `(no steering
  messages)` wording rather than an empty box, and an entry the hub holds no
  body for says so instead of showing an empty message. Sending through the
  form refreshes the panel immediately, so an operator sees their own message
  without waiting out the 4s poll.
  The **iteration timeline** rows are clickable and keyboard-reachable
  (`tabindex=0`, Enter/Space, `.timeline-clickable[role=button]`,
  `data-iteration="<n>"`) and open that iteration's own story in the **same
  single `<dialog>`** as three distinctly LABELLED regions matching the
  on-disk layout (task 020, issue #18.1, restructured by #81), **outcome
  FIRST**: `#iteration-region-outcome` — phase and approach, the absolute
  start/end instants, the duration (labelled `total` or `elapsed`), the exit
  reason (`clean exit`, `exit 7`, `error (exit N): …`, `iteration
  timeout`, `no-traffic timeout`, `interrupted (a signal ended the
  iteration)`, with an
  `[infra fault]` marker when the attempt was refunded), the model pi actually
  used, that iteration's tokens and cost, the steering it consumed, the task it
  verified; then `#iteration-region-input` — that iteration's own `prompt.md`,
  verbatim; then `#iteration-region-logs` — its full transcript. Outcome
  leading means `exitCode: -2, interrupted: true` is readable without
  scrolling past the transcript. Each region's body is one of the `outcomeText`/
  `promptText`/`logsText` strings
  `GET /api/runs/<id>/iterations/<n>` formatted (see above), inserted as text
  nodes only, so a transcript full of `<` survives as text and the hub says
  exactly what `ralphctl iteration <run> <n>` says. The endpoint is on-disk
  only, so this works for a run whose container is long gone — hence no
  snapshot label on this dialog.
  A **degraded** run (`health: degraded`/`infraWait` set — the run is
  sitting out an endpoint outage; see docs/api.md) gets a visually
  distinct card (`.card.degraded`) carrying the attempt number, phase,
  error, episode wait against the outage budget, a countdown to
  `nextAttemptAt` that ticks every second, and a **retry now** button
  posting to `/api/runs/<id>/retry`. The button appears only while a
  backoff wait is actually pending and only when the run's API is
  reachable: on a dead run the card says `read-only on-disk snapshot` and
  offers no button.
  Both the degraded block and a **failed**/**aborted** run's `state:` pill carry
  a **fault badge** (task 026, issue #18.4): a `<button class="fault-badge"
  data-fault-badge="infra-wait|state">` — keyboard-reachable, Enter/Space from
  the platform — opening the run's fault explanation in the same single
  `<dialog>`. The body is the `text` string `GET /api/runs/<id>/fault` formatted
  (see above), i.e. exactly what `ralphctl fault <run>` prints, as text nodes
  only: the classification the engine acted on, which row of `engine/faults.py`'
  signature table matched (family, pattern and the substring that matched), the
  run's position on the retry ladder with its own recorded backoffs, and how much
  of the outage budget is spent. Because the endpoint is on-disk this works with
  the container long gone — and a run that never faulted carries no badge, so
  there is nothing to click and nothing to explain.
  The **usage card's cost cell** is a `<button class="cost-cell"
  data-cost-cell="total">` (task 028, issue #18.5) — keyboard-reachable,
  Enter/Space from the platform — opening this run's cost breakdown in the same
  single `<dialog>`. The headline stays exactly the `costDisplay` string the card
  always showed; the dialog body is the `text` string `GET /api/runs/<id>/cost`
  formatted (see above), i.e. exactly what `ralphctl cost <run>` prints, as text
  nodes only: the per-phase and per-approach buckets, and whether each figure was
  quoted by the provider, derived from the host-side rate table, a partial
  subtotal or `unavailable`. Because the endpoint is on-disk this works with the
  container long gone — and a run that reported no usage at all has no cost cell
  to click.
  A run whose post-terminal **reflection failed** (`reflect.ok: false`)
  gets a `.reflect-failed` line -- `reflection: failed (<error>)`, the same
  wording `ralphctl status` prints -- since the failure deliberately leaves
  `state`/`verdict`/`reason` untouched; a successful or absent reflection
  adds nothing.
  A run flagged **`containerGone`** (task 024: recorded in any
  non-terminal state, with a usable endpoint record whose API does not answer)
  gets the same warning treatment as a degraded card
  (`.card.warning`, sharing one CSS rule with `.card.degraded`) plus a
  `.container-gone` block saying the container appears gone and pointing at
  `ralphctl repair <run-id>` for the authoritative docker-side diagnosis —
  the hub only knows the API stopped answering. Without it the only hint was
  the `live: no (on-disk snapshot)` row, which reads identically for a
  finished run that is unreachable by design.
  A run with an **`endpointReason`** is not called gone: its row is
  highlighted and reads `⚠ endpoint record <reason>` where the gone marker
  would be, and its card says the same and names `ralphctl repair <run-id>
  --record-address`.
  A **delete** control (task 031, issue #19) sits in the run-detail action bar
  next to **view PRD**, and in every run-list row: a `<button
  class="delete-run" data-delete-run="<id>">` that opens a confirmation naming
  the run id and listing what will be removed (container, siblings, run dir,
  job config — `ralphctl rm --force`'s own removal), with **cancel** and
  **delete** buttons. The confirmation is a `<dialog id="delete-dialog">` and
  goes through the *same* single-dialog invariant as every text dialog above,
  so it cannot stack on one of them or on the 4s refresh behind it. Whether the
  button is offered at all is the server's `deletable` answer (see
  `DELETE /api/runs/<id>`), never a state comparison re-spelled in JS: for an
  active run — or one whose state the hub cannot establish — it renders
  **disabled** (`data-delete-refused="1"`) with the server's own
  `deleteRefusal` sentence shown beside it, so an operator learns *why* instead
  of finding a missing button. Confirming removes the row from the list
  immediately (the list reloads rather than waiting out the poll); on the
  detail page there is no run left to show, so the hub returns to the run list.
  A refusal that arrives anyway (the run started again between the poll and the
  click) is shown in the dialog verbatim rather than swallowed.

Browser e2e coverage (PRD req 23a): `tests/e2e/test_browser_hub.py`, marked
`@pytest.mark.browser`, drives a real Chromium via the external
`playwright-cli` tool (shelled out to, never imported) against a real
`ralphctl ui` server, proving the run list renders fixture runs, the run
detail view renders a real task table and iteration timeline from a live
test engine, and submitting the steering form creates a real file under
the run's `steering/` directory. Screenshots of each view are saved to
`artifacts/screenshots/hub/`. The whole module skips cleanly (all tests
`SKIPPED`, not errored) if the `playwright-cli` binary isn't on `PATH`.
- No build step: the JS is hand-written, talks only to the JSON endpoints
  above via `fetch()`, and ships as-is inside the wheel (verified by
  building the wheel and listing its contents — no `package.json`/
  `node_modules`/bundler output anywhere in the tree).

## Run callbacks: what wakes one and what it receives

A callback is a command on the client machine that is told when a run needs attention or
ends. It gets ids, times, and a type and reason from the lists below, never text written by
a model or a job. A call is a hint: the run's own record is the truth, so look up the rest
with `ralphctl`.

Each wake-up comes from a line of the run's `events.jsonl`, except the endings that no line
tells. **An event the table does not name wakes nobody**, and `notification.*` events change
nothing.

| `type` | `reason` | source | when |
|---|---|---|---|
| `input_needed` | from the park, below | `input.parked` | the run waits for an answer. Not when `timeoutAtPark` is true |
| `input_needed` | `reminder` | `input.reminder` | each such event: something [still waits for you](#reminders-of-a-parked-run), in a park or while the run goes on. `items` names all of it by its ids (a question, `P1`, a deferred task, a refused ruling's file), as far as they take 32 KiB; `ralphctl status` has the [whole list](#what-waits-for-you) with the commands |
| `input_needed` | `petition` | `petition.filed` | each such event without `atPark`: a worker petitioned about its task, which `task` names. The run is not parked: that task waits for your ruling and the others go on, see [below](#a-petition-wakes-you-at-once) |
| `input_needed` | `ruling_refused` | `amendment.refused` | each such event, one for each refused ruling: the engine could not apply your `ralphctl amend` to the task, which `task` names. `ralphctl status` says why, see [above](#a-refusal-the-engine-makes-later); rule again |
| `input_needed` | `declared`, `operator_files`, `long_wait` | `deferred_wait.operator_needed`, by `reason` (`declared`, `operator_files`, `long_wait`) | each such event. The run is not parked, see [below](#a-wait-that-is-not-a-park) |
| `task_failed` | none; `task` names it | `task` with `newStatus: "failed"` | each such event |
| `plan_rejected` | `peer_plan_review` | `plan_review.rejected` | each such event |
| `review_rejected` | `final_review`, `peer_gate` | `approach.verdict_recorded` with `verdict: "rejected"`, by `channel` (`review`, `verdictGate`) | each such event |
| `review_rejected` | `phase_review`, `phase_peer_gate` | `phase_gate.rejected`, by `judge` (`review`, `verdict_gate`) | each such event; a phase rejection that parks the run instead is `input_needed` |
| `review_rejected` | `mid_plan_review` | `approach.mid_plan_review_cure` | each such event, whatever its `admitted` says |
| `budget_near` | `iterations`, `deadline` | `budget.warning`, by `budget` (`iterations`, `deadline`) | each such event |
| `budget_near` | `spend` | `spend.warning` | each such event |
| `run_ended` | `succeeded`, `failed`, `aborted`, `exhausted` | `state`, by `state` (`succeeded`, `failed`, `aborted`, `exhausted`) | the ending of a launch |
| `run_ended` | `container_died`, `stopped` | no event | the ending of a launch whose container is gone |

- **The reason of a park:** for kind `findings`, its `trigger`: `incurable`,
  `reviewer_escalation`, `last_cure_pass`, and `cure_rounds_spent` as `cure_ceiling`. For
  the other kinds: `secret`, `petition_hold`, `verified_unchanged`, and for `dead_end` its
  `deadEndKind`: `unreachable` as `unreachable_tasks`, `no_selectable` as
  `no_selectable_tasks`, `stagnation`, `validation_exhausted`, `plan_not_accepted`.
- **`other`** is the reason when an event meets its row but its value for the reason is not
  listed. The value itself is never delivered. A `state` event with a value the table does
  not name meets no row. `dead_end.detected` is not in the table: the park of a dead end
  wakes you, its detection does not. Nor is `input.updated`: after your ruling the run is still parked,
  and its question is brought up to date.
- <a id="a-petition-wakes-you-at-once"></a>**A petition wakes you at once.** A worker that finds its task impossible as
  written petitions (`petition` in its report, or the verdict `unsatisfiable`). The task
  becomes `petitioned`, no iteration works on it, and the run goes on with the others, so
  `ralphctl answer` has nothing to answer. The petition has an id (`P1`, `P2`, ... in the
  order of filing, never used again in the run) and stands with its obligation, type and
  evidence under `petitions` in the run's `tasks.json`. Rule on the task with
  [`ralphctl amend`](#ralphctl-amend-run-id-task-id-text) and the petition's id
  (`--petition`): new criteria, `--clause`, `--waive`, `--reopen` or `--status`.
  A petition that leaves the run nothing else to do parks it at once: then the park's
  wake-up is the only one (`petition_hold`, or `unreachable_tasks` when other tasks wait behind
  a dead one), and its `items` name the petitions.
- <a id="a-wait-that-is-not-a-park"></a>**A wait for a deferred task is not a parked run.** The reasons `declared` (the worker
  said the task waits for a person), `operator_files` (its condition looks for a steer, a
  ruling or an amendment) and `long_wait` (idle for 6 hours, which need not mean that you
  are needed) ask no question, so `ralphctl answer` has nothing to answer. What moves the
  run is a steer (`ralphctl steer`), a ruling (`ralphctl rule`), an amendment
  (`ralphctl amend`), or taking the deferral back ([`ralphctl undefer`](#ralphctl-undefer-run-id-task-id)).
  `ralphctl status <run>` shows the task and since when, and a configured `notifier_url`
  is sent one message for each such event.
- A **launch** is one job container of a run: `start` makes the first, each `resume`
  another. A launch has one ending. `exhausted` means a budget ran out and the run is held,
  resumable with a top-up; it is an ending because the container ends.
- **A container that is gone without an ending in the record** is `stopped` when the host's
  record of an operator's stop, `operator-stop.json` in the run's control directory, names
  the launch's container. `ralphctl abort`, `stop`, `rm --force` and the hub's delete write
  it. Otherwise it is `container_died`, also for a launch whose container is not known:
  nothing the job writes makes an ending `stopped`. The limits of an operator's stop under
  [`doctor --fix`](#ralphctl-doctor---fix-self-recovery-sweep) apply. For a run that was
  there before its subscription, the container of the first launch is the one that the
  run's `namespace.json` records, never one named in `host.json`. A `resume`
  notes the ending for the launch it replaces. Otherwise docker is asked: it takes two answers of
  exited or absent, at least 60 seconds apart, with nothing added to the record in between.
  A docker that does not answer decides nothing.
  It is asked about the launch's container id, and while that is not known about the job
  container's name under the run's own [recorded prefix](#recorded-prefix), whatever the
  setting is. A run that has lost that record is not asked about by name: such a launch ends
  through the run's record or a `resume`.
- One situation can give two wake-ups, for example a rejection and the park that follows.

A callback reads one line of UTF-8 JSON on stdin, then end of file:

```json
{"id": "call-…", "time": "2026-01-02T03:04:05Z", "events": [
  {"id": "ev-…", "run": "my-run", "time": "2026-01-02T03:03:20Z", "type": "task_failed", "task": "020"},
  {"id": "ev-…", "run": "my-run", "time": "2026-01-02T03:03:58Z", "type": "input_needed", "reason": "cure_ceiling"}]}
```

| field | meaning |
|---|---|
| `id` | the call's id |
| `time` | the call's time, UTC |
| `events` | the wake-ups; each run's stay in the order of its record, and the runs are merged: next comes the run whose first remaining event has the earliest time, then by state directory and run id |
| `folded` | only in a call over 64 KiB: the events that are not listed one by one (below) |
| `events[].id` | `ev-` plus 24 hexadecimal characters; the same whenever the event is delivered again, and different for one run id in two state directories |
| `events[].run` | the run id |
| `events[].time` | the event's time, UTC. When its `ts` is no time with a zone, or lies in the future at the first read, the time of that first read, which stays the same while the event waits, until the [callback process](#the-callback-process) is started again and reads it anew |
| `events[].type` | from the table |
| `events[].reason` | from the table, where it gives one |
| `events[].task` | the id of the failed task, or of the one that was petitioned or ruled on, each under its own rule. A failed task's id (`task_failed`) is delivered only when it matches `(cure-\|retake-)?[0-9]{1,6}(-[0-9]{1,6}){0,3}[a-z]?`. The id of a petitioned task or of one whose ruling was refused (reasons `petition` and `ruling_refused`) is delivered when it is one word, `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`, as the ids of every plan are. An id that its rule does not admit is left out: find it with `ralphctl tasks` |
| `events[].items` | in a `reminder`, the ids of the parked questions that wait, 12 hexadecimal characters each; in the wake-up of a park whose question lists petitions, their ids (`P1`, `P2`, ...) |
| `events[].stateDir` | the run's state directory, only when it is not `~/.ralphd` |

The record is written inside the job, so nothing in it is copied unchecked.

**The call's id** is `call-` plus 24 hexadecimal characters of a SHA-256 over the ids of all
the events it covers, folded ones included, so a retry that covers the same events has the
same id.

**A backlog is never split over several calls.** When the line would be larger than 64 KiB,
events are folded until it fits or nothing is left to fold: first those that are neither
`input_needed` nor `run_ended`, in the order above, then those two. A folded group is one
entry per run and type, and is never dropped, so a call of folded groups alone can be larger
than 64 KiB:

```json
{"id": "call-…", "time": "2026-01-02T03:04:05Z", "events": [],
 "folded": [{"run": "my-run", "type": "task_failed", "count": 812,
             "firstId": "ev-…", "lastId": "ev-…"}]}
```

`stateDir` is in a group as it is in an event. Look up what a group stands for with
`ralphctl`.

**When a call is made.** One call covers everything that waits for one command, over all its
runs.

- A burst is one call: it goes out 45 s after the time of the earliest waiting event, or at
  once if that moment is past.
- `run_ended` goes at once, with everything that waits.
- After time offline everything waiting goes out as one call. A container's death needs its
  two looks at docker and can follow as a call of its own.
- Events that arrive during a call wait for the next one.
- A successful call (exit code 0) covers its events for good. A failed one covers nothing:
  the next try comes after 30 s, then 1, 2, 4, 8 and from then on every 10 minutes, without
  an end, and sends everything that waits by then. New events, `run_ended` included, do not
  shorten a pause. A success resets the pauses, and a restart of the process keeps them.
- A failing command is shown as `{"since", "tries", "last", "nextTryAt"}`. `last` is
  `exit <n>`, `signal <n>`, `timeout` (the command ran over 120 s), `interrupted` (the
  process that made the call died) or `not started`.
- The same event can be delivered twice, for example after a crash between the command's
  success and its being noted. It has the same `id` then.

### How the command is run

- `/bin/sh` runs it from a script file in the callbacks directory, so the registered text is
  in no argument list of a process that ralphd starts. The JSON is on stdin only, never in an
  argument or an environment variable. The output is discarded.
- The working directory is your home.
- The environment holds only these variables, as they were when the callback was registered:
  `HOME`, `USER`, `LOGNAME`, `SHELL`, `PATH`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TZ`, `TMPDIR`,
  `XDG_RUNTIME_DIR`, `XDG_CONFIG_HOME`, `XDG_STATE_HOME`, `XDG_DATA_HOME`, `RALPHD_DOCKER`,
  `DOCKER_HOST`, `DOCKER_CONTEXT`, `DOCKER_CONFIG` (the shell may add its own, such as
  `PWD`). Registrations of the same command share their calls, which use the variables of the
  newest one. A command that needs a secret reads it from its own file.
- After 120 s its process group gets SIGTERM, and SIGKILL 10 s later; that is a failure.
- Success is exit code 0. A busy receiver exits non-zero and is tried again.
- A call ends when its shell ends, and what is left of its process group is then killed. Work
  that is meant to outlive the call has to leave the group.
- One call at a time per command; different commands do not wait for each other. Removing a
  registration does not stop a call under way.

### The callback process

One background process per user makes the calls, for the runs of every state directory.

- While a registration is live, every `ralphctl` command starts it if it is not running. The
  command's output and exit code stay as they are. A crash or a reboot needs no clean-up.
- It is detached: no terminal, the working directory `/`, and only the
  [variables a call gets](#how-the-command-is-run), plus `RALPHD_CALLBACKS_DIR` when it is set. It looks at the records every 2 s.
- It exits when no registration is live: every run's latest launch has ended and all of it
  has been delivered. It also stays while a file of a deleted run could not be removed, or a
  registration or run file cannot be read, and tries again at every look. SIGTERM ends it at once; a call under way goes on and keeps its result.
- After an upgrade of `ralphctl` it replaces itself with the new code.
- It logs to `log` in the callbacks directory (`~/.local/state/ralphd/callbacks/`), at most
  1 MiB plus one older `log.1`. The log never holds a command or text from an event.

#### `on-event install` and `uninstall`

Without a service, calls that are due after a crash or a reboot wait for your next `ralphctl`
command. `ralphctl on-event install` has the service manager of your user start the process
at login:

- **systemd** (a user manager that `systemctl --user` reaches): it writes
  `ralphd-callbacks.service` in your unit directory (`$XDG_CONFIG_HOME/systemd/user`, else
  `~/.config/systemd/user`), enables it and starts it.
- **macOS**: it writes the launchd agent `ralphd.callbacks`
  (`~/Library/LaunchAgents/ralphd.callbacks.plist`) and loads it.
- **Neither**: it installs nothing, says that callbacks continue with the next `ralphctl`
  command, and exits `1`.

The definition runs the same process as `ralphctl` starts, with the Python that ran
`install`, and restarts it only after a failure. It holds no registered command and no
environment, so the service uses the default callbacks directory. A service that finds
nothing registered, or a process already running, ends at once; `ralphctl` starts the
process on demand as ever. When the process ends, systemd leaves alone what a command left
running outside its process group.

A systemd user service starts at boot, without a login, only with lingering enabled
(`loginctl enable-linger`). `install` says so and does not enable it.

`ralphctl on-event uninstall` disables and removes what `install` wrote, and exits `0` when
there is nothing. Both verbs can be repeated; a repeat of `install` restarts a running
service only when its definition changed. **A stop by the service manager, for example at
logout or shutdown, may kill a call under way. That call is then made again,** with the same
event ids.

With `--json`, `install` prints `{"manager": "systemd"|"launchd", "installed": "<file>"}`,
with a `note` about lingering for systemd, and `uninstall` prints `{"removed": ["<file>"]}`,
an empty list when there was nothing. Both exit `1` when the service manager refuses a step
or does not answer. A definition that `uninstall` could not disable then stays, and one that
`install` was about to change is put back; repeat the command when the manager answers again.

### Limits of a callback

- Calls are made only while the client machine is on, and a wake-up not delivered before
  `rm` is lost.
- Delivery can repeat, with the same event ids. One exception to "same": removing a run's
  last registration removes what ralphd noted of its launches, so registering again can give
  the run's current ending a new id.
- **Register after `resume` has returned.** A first registration that races a `resume`, or
  comes before the first `budget_seeded` line of a container that an older `ralphctl`
  launched, can take the previous launch's ending for the current one and go idle. Wake-ups
  and the ending of that launch may then be missed.
- A `resume` by an older `ralphctl`, or from another user's account, is not seen as a new
  launch: its wake-ups and its ending may not be delivered.
- A record whose end was cut off is read again, so events can repeat. A change further up
  that leaves the first and the last read line in place is not noticed, and after a cut back
  into an earlier launch an ending can be missed.
- If the process that makes one call is killed, the command has no time limit any more, and
  the next call waits until every process that kept the inherited lock file open has ended,
  a detached one included. A command or child that closes or unlocks that file, for example a
  program that replaces the shell and closes what it does not know, is not waited for, so a
  retry can run beside it.
- A stop by the service manager may kill a call under way, which is then made again.
- A workspace that contains your home shows the callbacks directory, the registered commands
  included, to the job, as it does every other file there. Which directories a run mounts is
  not checked for this. ralphd's own records have the same limit; there, `start` and
  `resume` [warn of such a mount](#mounted-paths).

## Notes for AI agents driving ralphctl

- Always pass `--json`; parse stdout only.
- `start` is asynchronous by default; poll `status` or stream `--json watch`.
  A simple completion wait: `ralphctl --json watch <id> | jq -c 'select(.type=="state")'`
  — it exits at the run's real terminus, including on a resumed run whose log
  still carries the previous episode's terminal event.
- Steering is cheap and safe (applies at iteration boundary); `--now` interrupts
  work in progress — use only to stop active harm, not to reprioritize.
- Do not edit files under `~/.ralphd/runs/<id>/` except `steering/`; everything
  else is engine-owned.
- Treat `verdict: "verified"` as the only success signal; `state: "succeeded"`
  without it cannot occur, but `failed` still leaves useful state — read
  `review-findings.md` and `notes.md` before retrying with `resume` or a new job.
