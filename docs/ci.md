# CI: the lanes, where they run, and what a maintainer needs to touch

ralphd's CI is the [`Jenkinsfile`](../Jenkinsfile), run by the multibranch job
`ralphd/ci` on the operator's homelab Jenkins
(`https://jenkins.wisent-owl.ts.net/`, tailnet only). It replaced GitHub
Actions and the self-hosted runner pool in October 2026: there are no
workflows, no runner scaler and no GitHub Pages site any more. The tiers
themselves (what they cover and what they cost) are `docs/testing.md`; this
page is only about who runs them and when. It never cites a commit sha or a
build's counts: look at the Jenkins build itself.

## The job

- **`ralphd/ci`**: multibranch, GitHub branch source `n-orlov/ralphd`. A push
  reaches Jenkins through a GitHub webhook and builds that branch at once; an
  hourly branch scan catches anything a missed webhook dropped. Only branches
  with a `Jenkinsfile` are built; pull requests are not discovered (a pull
  request's branch is built as a branch). There is no fork trust gate: only
  branches of this repository are ever built.
- **Agent:** label `ralphd-dedicated`, one dedicated 8-CPU node reserved for
  this project's builds, where the agent user can run Docker (root-equivalent
  on that host, which is fine only because every build is trusted code). Every
  lane runs in its own container through that Docker.
- Builds of one branch never overlap (`disableConcurrentBuilds`); a build is
  never cancelled by a newer push, it finishes and the next one starts.
- Builds of different branches never overlap either: the whole pipeline holds
  the lockable resource `ralphd-ci` (plugin `lockable-resources` on the
  controller), and a waiting build queues on it. The lanes are sized for the
  whole agent; on 21 Oct 2026 a nightly whose lanes ran beside another
  branch's cells took the fast tier past its 1800 s bound.
- The workspace persists between builds, so the Prepare stage first hands back
  whatever the previous build's containers wrote (`ci/jenkins-reap.sh`) and
  then cleans to the checkout (`git clean -ffdx`).

## Stages

| stage | what it does |
|---|---|
| Prepare | Decides whether this is a nightly build, reaps leftovers, builds the two lane images if their tag is missing: `ci/jenkins-image.sh browser` (from `ci/browser/Dockerfile`) and `ci/jenkins-image.sh docker-tier` (`ci/docker-tier/Dockerfile`: Python 3.12 plus the Docker CLI). Each is tagged `ralphd-<name>-ci:<hash>`, the hash of the files under `ci/<name>/`, so an unchanged directory is never rebuilt and nothing is pulled from or pushed to a registry. |
| Tiers | Four lanes in parallel, below. A failed lane marks the build red; the other lanes still finish. |
| Arm64 image | Nightly only, and only when `ARM64_AGENT_LABEL` is set, below. |

Each lane is `ci/jenkins-lane.sh <lane> <minutes> <image> <docker options> --
ci/jenkins-tier.sh <tier>`. The lane script makes a fresh `git clone --local
--no-hardlinks` of the build's commit under `.lanes/<lane>/src` (full history,
which several tests read; copied, not hardlinked, because the lane hands its
tree to uid 1000 and a shared pack would then belong to it in the workspace
too, which `fs.protected_hardlinks` stops the next lane from linking), mounts it at the same path inside the container, and runs the
tier as uid 1000 (`ci/jenkins-lane-entry.sh`, `setpriv`; several tests
expect a uid-1000 account, as a ralphd job image has), with the host's docker
group added when the socket is mounted; `ci/jenkins-reap.sh` hands the files
back to the agent's uid. Each container is
labelled with the build, so an aborted build's containers are removed by the
lane's own trap or, at the latest, by the next reap.

| lane | stage timeout | image | limits | command |
|---|---|---|---|---|
| Lint | 15 min | `python:3.12.3` (digest-pinned) | 4 CPUs of 4-7 | `ruff check . --select E9,F63,F7,F821` |
| Fast | 45 min | `python:3.12.3` | CPUs 0-3 (`--cpu-shares=4096`), 12 GB, 4096 pids | `pytest -q -m fast -n 4 --dist loadfile --max-worker-restart=2 --timeout=120` |
| Docker | 120 min | docker-tier | 4 CPUs of 4-7, 12 GB, 4096 pids, host docker socket | `pytest -q -m docker --max-worker-restart=2 --timeout=120` |
| Browser | 60 min | browser | 4 CPUs of 4-7, 16 GB, 4096 pids, 1 GB shm | `pytest -q -m browser --max-worker-restart=2 --timeout=120` |

The lanes share one dedicated 8-CPU node. The Fast lane has CPUs 0-3 to
itself, with four times the default CPU weight against the Docker lane's
unpinned sibling containers; the other lanes share CPUs 4-7. Only this
project's builds run on the node, so the Fast lane is isolated from other
projects' load as well as from the other lanes' scheduling. Several fast tests
hold millisecond-scale deadlines that miss when the lanes contend (the old
runner scaler avoided that by never admitting more than 11 CPUs of jobs at
once). A node with fewer than 8 CPUs needs these sets changed.

The Docker lane's sibling containers are started on the agent's Docker, which
is why the lane's checkout sits at the same path inside and outside its
container. The tier tags its images `ralphd:test-<RALPHD_RUN_ID>` (unique per
build) and removes them when it exits.

**Nightly lane:** `main` is built every day at 02:23 (`cron`, on `main` only),
and any build started with the `EXTENDED` parameter (off by default) runs the
same way, plus the Arm64 image stage below. The build description says
"nightly". The six dev-layout cells that once ran here are gone
(`ci/jenkins-devlayout.sh`, its stage and its test module): the install-variant
workers in the Docker lane check what they did (`docs/testing.md`), and a guard
(`tests/unit/test_dev_layout_removal_guard.py`) fails when one of those files
comes back or a lane references it.

**Arm64 image:** the full matrix (a nightly or `EXTENDED` build) also builds
`container/Dockerfile` for `linux/arm64` on an arm64 agent
(`ci/jenkins-arm64-image.sh`), but only when the `ARM64_AGENT_LABEL` parameter
(empty by default) names that agent's label; with it empty the stage does not
run. `container/Dockerfile` maps BuildKit's `TARGETARCH` to the docker static
archive's arch (`x86_64`, `aarch64`) and `ci/browser/Dockerfile` installs Google
Chrome on amd64 and Playwright's Chromium (linked at Chrome's paths) on arm64,
because Google ships no Linux arm64 Chrome; `container/Dockerfile` does the
same for its own browser.

**Lane safeguards.** Every pytest lane passes `--max-worker-restart=2` (a
crashing xdist worker is restarted at most twice, then the controller stops
instead of looping) and a per-lane `--timeout=120`, equal to the global
`pyproject.toml` bound and overridden only by a node's own marker; a guard
test (`tests/component/docs/test_lane_flag_guard.py`) fails on a pytest lane in
the `Jenkinsfile` or `ci/jenkins-tier.sh` without either. The `Jenkinsfile`
sets `RALPHD_TEST_WAIT_SCALE` (the scale of the tests' event-wait bound,
`docs/testing.md`) once per agent class, and the lane script passes it into
the container.

**Reruns.** No lane reruns a failure: there is no `--reruns` in `pyproject.toml` or in the
`Jenkinsfile`, and a node that fails once fails the lane.

**Telegram:** every build posts one message to the homelab notifier through
`notifyTelegram` from the homelab shared library (`@Library('homelab')`), last
in `post { cleanup }` so it carries the final result. Only a red or aborted
build of `main`, or a red nightly, makes a sound; everything else arrives
silently.

## The shard plan

The shard plan cuts the `unit`, `component` and `e2e and gate` selections into whole-module
shards from recorded durations. It is prepared for per-shard gate stages and nothing consumes
it yet: the `Jenkinsfile` still runs the four lanes under [Stages](#stages), and the stages
that read the plan, take its label parameters and its target and count values are a later
change. The cut is the checked-in
[`ci/shard-plan.json`](../ci/shard-plan.json), written by
[`ci/shard_plan.py`](../ci/shard_plan.py) (stdlib only). The plan holds, per selection, the
`pytest -m` expression, the label parameter its shards' `node()` takes
(`AGENT_LABEL`, and `DOCKER_AGENT_LABEL` for `e2e-gate`, whose shards carry
`needs_docker_label: true`), and the shards: an id, the recorded seconds and the module paths.
A module is never split. The e2e gate's `inseparable` list names any gate module the L2 harness
cannot run apart from another, with the reason; it is empty because each gate module runs in
its own pytest session on its own stack (`e2e_gate_inseparable` in the plan says why).

**How many shards.** The count is derived, never fixed: modules are placed longest first into
shards of at most a target duration of recorded test time (default 240 s), and a module longer
than the target is a shard of its own. Two values change that, as a flag of the script or as
an environment value (once the gate stages that read the plan define a Jenkins parameter of
the same name, it reaches the script as one):

| value | flag | effect |
|---|---|---|
| `SHARD_TARGET_SECONDS` | `--target-seconds` | recorded seconds per shard; a smaller target gives more shards |
| `SHARD_COUNT` | `--shards` | an explicit count for each selection, clipped to its number of modules (an inseparable group counts as one); no shard is left empty, even when modules recorded 0 s; beats the target |

A flag beats the environment, and a count beats a target. Recorded time is the sum of a node's
junit `time`, as the build measured it (under `-n 4`, so it runs ahead of wall time). A node
the durations never saw counts 0.1 s.

**Regenerating.** Durations come from a Jenkins build's archived junit XML. Regenerate after a
test module is added, moved or removed, because the guard fails on a collected node in no shard:

    ci/shard_plan.py --build-url "$JENKINS_URL/job/ralphd/job/ci/job/<branch>/<build>"
    ci/shard_plan.py --junit <dir-or-file.xml> ...      # the same, from junit already on disk
    SHARD_TARGET_SECONDS=120 ci/shard_plan.py --junit <dir>
    ci/shard_plan.py --check                            # the guard alone, against a real collection

`--build-url` reads `$JENKINS_USER` and `$JENKINS_TOKEN` when they are set. The script runs one
`pytest --collect-only` session, so it needs the dev venv.

**The guard.** `tests/component/docs/test_shard_plan.py` compares the plan with the node set of
that collection for the three selections. It fails on a collected node whose module is in no
shard, on a module in two shards, and on a planned module that collects nothing any more. The
same module proves the cut over a checked-in fixture of junit durations: a smaller target gives
more shards, an explicit count overrides the target, no module is split, and no shard exceeds
the target unless it is one module longer than the target.

## Reports

Everything is on the Jenkins build page, built in `post { always }` so a red
build has them too (`ci/jenkins-report.sh`):

- **Test Result**: the lanes' JUnit files. It never marks a build unstable on
  its own: the lanes decide.
- **Allure**: every lane's Allure results merged into one
  report by `scripts/allure_report.sh`. Its `history/` is archived as
  `allure-history/` and copied into the next build of the same branch, so
  trends carry over per branch. `scripts/allure_env.sh` writes the commit,
  branch, build and image into each tier's results.
- **CI summary**: the lint verdict and ruff output, the per-tier counts from
  `scripts/allure_summary.py`, and every inner bound that ran out (below),
  rendered as HTML by `ci/jenkins-report.sh`: headline tiles, a tier table,
  and a collapsible ruff section (open when lint failed). Light/dark, no
  JavaScript.
- **Build page summary line**: pass/fail/skip/flaky counts, linking to both
  reports.
- **README badges**: `build` (the plugin's own), and `tests` and `lint`, which
  `post { always }` declares on every build ("not run" until the build fills
  them in). Jenkins stays on the tailnet; the homelab's public nginx proxies
  `https://int21h.mooo.com/jenkins-static/ralphd/ci/<branch>/<id>.svg` to the
  badge endpoint, because the `ralphd` folder grants anonymous
  `Job/ViewStatus` (badges only). The README shows `main`'s, each linked to its
  report in the last completed build; those links open on the tailnet only.
- **Artifacts**: the CI summary, the JUnit files, `allure-history/` and the
  timeout evidence.

## Bounds, timeouts and aborts

Every step that can consume real wall clock (each venv build, each tier)
runs under **`scripts/run_bounded.sh <seconds> <label> -- <command...>`**,
whose bound is set below the lane's stage timeout and clamped further to what
is left of it (`RALPHD_JOB_STARTED_AT`, `RALPHD_JOB_BOUND_MINUTES`, less a
120 s tail). If the bound wins, it records the expiry first -- a
`RALPHD_TIMEOUT_KILL:` marker line in the log and an `*.expired` evidence file
in the lane's `RALPHD_TIMEOUT_EVIDENCE_DIR` -- then sends TERM, KILL after a
grace period, and exits 1: an ordinary failure, with the reason in the log.

The inner bounds per lane (seconds) are pinned and never raised: lint 300 +
300, fast 300 + 1800, docker 600 + 6000, browser 600 + 2400. Each lane's sum stays under its stage
timeout less a 300 s reserve.

So a red lane is one of three things, and the build tells which:

- a test or lint failure: the tier's own output, and the reports;
- an inner bound that ran out: `RALPHD_TIMEOUT_KILL:` in the log and the
  bound's evidence file listed under "Inner bounds that ran out" in the CI
  summary -- this one is a statement about the commit;
- an abort (a person pressing abort, or the stage timeout itself firing when
  no inner bound did): Jenkins shows the stage as aborted, with no evidence
  file. An aborted lane is not a verdict on the commit.

## Guards

`tests/unit/test_jenkinsfile_guard.py` (fast tier) pins this page's rules, each
against a mutated fixture: the stage order and parallel lanes, each lane's
command, image, limits and timeout, each tier's commands and inner bounds
(`ci/jenkins-tier.sh`), that the bounds fit their lanes, the nightly cron,
`EXTENDED`, the reports, the badges, `notifyTelegram` last in
cleanup, the README badge block, and that the lane images are built locally
by content hash. `tests/component/engine/test_run_bounded_timeout_marker.py` holds
`scripts/run_bounded.sh` to the behaviour above.

## Changing CI

- A new tier or lane: a stage under Tiers, an arm in `ci/jenkins-tier.sh`, the
  guard's tables, this page and `docs/testing.md`.
- A lane image: edit `ci/browser/` or `ci/docker-tier/`; the next build sees
  a new hash and builds it once on the agent.
- A badge: declare it in `post { always }` and add it to the README block; the
  public proxy needs no change.
- Jenkins itself (plugins, agents, the job, credentials, the badge proxy) is
  configured as code in the operator's homelab repository, not here.
