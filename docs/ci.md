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
- **Agents:** every stage that takes a node takes its label from a Jenkins parameter
  (below), else from the site's `RALPHD_CI_*` globals, and fall back to `ralphd-dedicated`, one dedicated 8-CPU node reserved for
  this project's builds, where the agent user can run Docker (root-equivalent
  on that host, which is fine only because every build is trusted code). With no
  parameter set, the gate runs green on that one agent: a node with one executor
  runs its shard stages one after the other. Every shard and lane runs in its own
  container through that Docker.
- Builds may run at the same time, of one branch too: a newer push starts its
  own build beside the running one, which is never cancelled. Fleet capacity is
  the throttle; stages queue for executors (see [Concurrent builds](#concurrent-builds)).
- There is no lock across builds. The one lock is per resource and only the L2
  stages take it (see [Placement](#placement-labels-lock-and-retry)).
- The workspace persists between builds, so the Prepare stage first hands back
  whatever this workspace's earlier containers wrote (`ci/jenkins-reap.sh`) and
  then cleans to the checkout (`git clean -ffdx`).

### Concurrent builds

One branch runs one build at a time: `options { disableConcurrentBuilds() }` queues a new push or
parameterised build behind the running one (it does not abort it; `abortPrevious: true` would). Builds of
different branches, and of other jobs, still run side by side, and two builds on one agent get two
workspaces (`<job>` and `<job>@2`). Nothing a build creates is shared with a neighbour except where it is
safe to share:

- `ci/jenkins-reap.sh` removes only the containers labelled with this build's own `BUILD_TAG` or
  `RALPHD_RUN_ID` (both carry the build number and the shard), never by name, never node-wide and
  never by prune, and chowns and makes owner-accessible only `$WORKSPACE` (`tests/component/docs/test_reap_scope.py`).
  It and `ci/jenkins-shard-clean.sh` leave a container labelled `ralphd.reap=no`.
- Lane containers are named `ralphd-ci-<BUILD_TAG>-<lane>`; a docker shard's images are tagged
  `ralphd:test-<RALPHD_RUN_ID>`; the L2 stacks label every container, network and volume with their
  own attempt id and remove by that label. The one published host port (an L2 stack's)
  is docker's ephemeral pick (`-p <ip>::<port>`), never a fixed number.
- The wheelhouse cache under `.ralphd-wheelhouse/` is shared by every workspace of the agent. Two
  builds may publish the same `<hash>-<arch>` at once: each copies into a temp directory of its own
  and renames it onto the name, an atomic `rename(2)`, so the name only ever holds a whole copy (the
  loser's copy, moved inside the winner's, is taken back out); a complete wheelhouse is never
  removed or replaced (`tests/component/docs/test_wheelhouse.py`).
- Registry tags are content hashes (the image step's plan), so two builds pushing one tag push the
  same image.
- The L2 lock is per node (`ralphd-l2-<node>`) and is taken across builds and jobs alike, and so
  are the IO slots (`ralphd-io-<node>-<n>`, see "The IO exclusion"): a browser shard of one build
  never runs beside a docker-host shard of another on the same node.
- The report reads the Allure history of the last *completed* build (`lastCompleted()`, optional):
  a neighbour still running is skipped, and none at all starts a fresh history.

## The agent contract

The agents that run the extended docker shards must also let the daemon start a privileged
container: the e2e tests' isolated docker daemon is one (docs/testing.md "The isolated docker
daemon"). It runs beside the lane's container, outside the lane's memory limit, and keeps its images
in an anonymous volume. The test removes both; `ci/jenkins-reap.sh` removes the container an aborted
build left (it carries the stage's `RALPHD_RUN_ID`) but not that volume, which stays on the agent.

A CI agent is assumed to provide a docker daemon, a docker CLI (the statically linked one the repository
ships is enough), git and a POSIX sh, and nothing else: no python3, pip, uv, java, node, curl, jq or
bash on the agent, and no host library a tool would link against. Which agent a stage lands on is
whatever is free, so a step that leans on what one agent happens to have installed passes on that agent
and fails on the next (builds 9, 10, 12 and 14 each failed on a different host tool this way).

Every script the Jenkinsfile runs outside a lane container is therefore a `#!/bin/sh` script that
parses under a POSIX shell that is not bash, and its command words come from one documented list.
Everything else runs inside a throwaway container of the pinned image, as the lane uid (1000:1000),
with the wheelhouse mounted read-only when the command installs from it, through the lane wrapper
(`ci/jenkins-lane.sh`, a whole test lane) or its thin sibling (`ci/jenkins-step.sh`, one tool of a
controller step: the wheelhouse key and build, the shard plan, the risky-path check, the image step
and its docker CLI probe, the coverage combine and the report tools). A new step uses one of the two
wrappers and adds no `docker run` pattern of its own: the guard counts a `docker run`, `docker exec`
or `docker start` (or `docker container ...` of these) in a host-run script other than the two
wrappers as an offence, and so a docker subcommand it cannot read (computed, or after a global
option). The one named exception is `ci/jenkins-reap.sh`, which hands the workspace back to the
agent's account as root (`--user 0:0`), an identity the wrappers never take. The scripts that run on the agent are the ones `ci/jenkins-reap.sh`, `ci/jenkins-wheelhouse.sh`,
`ci/jenkins-images.sh`, `ci/jenkins-docker-login.sh`, `ci/jenkins-registry-login.sh`, `ci/jenkins-plan.sh`, `ci/jenkins-risky.sh`, `ci/jenkins-coverage.sh`,
`ci/jenkins-report.sh`, `ci/jenkins-lane.sh`, `ci/jenkins-step.sh`, `ci/jenkins-arm64-image.sh`,
`ci/jenkins-arm64-worker.sh` and `ci/node-health`. The scripts that only run inside a lane's container
(`ci/jenkins-lane-entry.sh`, `ci/jenkins-tier.sh`, `ci/jenkins-venv.sh`) may use bash and python.

The host-allowed list (the same three lines are in `tests/component/docs/test_host_dependencies.py`,
which fails when they differ):

**Tools:** `docker`, `git`

**POSIX utilities:** `awk`, `basename`, `cat`, `chmod`, `cp`, `df`, `dirname`, `grep`, `head`, `id`, `ls`, `mkdir`, `mv`, `rm`, `sed`, `sleep`, `tr`, `uname`

**Shell builtins:** `:`, `[`, `break`, `cd`, `command`, `continue`, `echo`, `exit`, `export`, `kill`, `printf`, `pwd`, `read`, `return`, `set`, `sh`, `shift`, `trap`, `true`, `wait`

Utilities that are common but not POSIX are not on it: `stat -c`, `mktemp`, `cp -a`, `date +%s`, bash
arrays, `[[ ]]`, `pipefail`. The lane's start time is stamped by its entry script inside the container,
and a lane reads the docker socket's group with `ls -n`.

**The guard** (`tests/component/docs/test_host_dependencies.py`). It reads the Jenkinsfile's `sh`
steps (a string literal, a name bound once to one, or a method that returns one, joined by `+`) and
every ci script they run, directly or through another host script, with a small shell scanner that
understands quoting, command substitution, heredocs, `case`, functions and the control keywords. The
text after the `--` of `ci/jenkins-lane.sh` or `ci/jenkins-step.sh` is the container's, and so is
what `docker run` is given; the command substitutions written in that text still run on the agent, so
they are read. It fails closed: every command word must be on the list, a function the script
defines, or one of the host scripts, and a word the scanner cannot read (a computed word, `eval`, `.`,
`sh` with something other than `-c <text>` or a ci script, a here-string, an unbalanced quote) is an
offence. Planted cases put `python3`, `pip`, `uv`, `bash -c`, `jq`, `curl`, `java`, `node`, an unknown
command, `env`, `xargs`, a computed word and an `eval` into a scratch copy of a host script, in a
substitution, a condition, a pipe, a function, a `case` arm and a `trap`, and into a scratch
Jenkinsfile `sh` step, and require red; the same commands behind a wrapper's `--` stay green. A second
group requires `#!/bin/sh` and none of the bash and GNU habits above, and runs `sh -n` on every
host-run script under dash (or busybox ash) when the host has one.

## Stages

The pipeline has no agent of its own (`agent none`): its shards would wait for nodes
the pipeline itself holds. Each stage that needs a node asks for one.

| stage | what it does |
|---|---|
| Prepare | Decides whether this is a nightly build, reaps leftovers and reads both plans: `ci/jenkins-plan.sh` prints one line per shard from [`ci/shard-plan.json`](../ci/shard-plan.json), cut again when a parameter asks for another target or count (next section), and one per extended shard from `ci/extended-plan.json`, on every build. Then it builds the wheelhouse (`ci/jenkins-wheelhouse.sh build`) and stashes it, builds and stashes one for each other architecture the stage labels run on, and builds every image once through `ImageSet` (`ci/jenkins-images.sh`, next section but one) on one node of the image label. A failure is caught (`catchError`): the stage and the build are marked FAILURE, and the stages below still declare themselves, skipped. |
| Gate | One `parallel` map of self-contained stages, below: every stage any scope can run, in one fixed order. A failed shard or lane marks the build red; the others still finish. |
| Arm64 image | Nightly only, only when `ARM64_AGENT_LABEL` is set and only after a Prepare that passed: the arm64 image build and an arm64 worker, below. |
| Risky paths | The last stage: reports whether the full matrix is required for this branch's diff against main, [below](#the-risky-path-rule). Skipped after a failed Prepare. |

**One stage set, one order.** Jenkins' stage view keeps its columns only while every build shows the same
stages in the same order; a build with another set starts its history again. So Gate declares, on every
build, every stage any scope can run, in a fixed order: every extended shard of `ci/extended-plan.json`
first, then Lint, the gate plan's shards, then the other lanes (Browser gate). A stage outside this build's
scope is still declared and only echoes `skipped: not in this build's scope (<reason>)`, taking no node:
the reason is `the full matrix is off` (an extended shard on a gate build), `ONLY_STAGES does not select
it`, or `Prepare failed`. `stage()` is the first step of every branch closure, run or skipped (before `catchError`, before
`twoTries` asks for a node): parallel branches advance one CPS step at a time, so a branch with one step
more before its `stage()` creates its stage later and the order moves between a full and a scoped build.
The stages are therefore created in the map's order, never in the order agents come free, and a retry on
another agent runs inside the same stage (the unit guard checks every branch maker's first step). Jenkins' own "skipped" marking
(`Utils.markStageSkippedForConditional`) needs a script approval the controller does not carry, so a
skipped stage shows green with that one line. Arm64 image and Risky paths are declarative `when` stages
and show skipped the usual way. A Prepare that fails before it reads the plans (no checkout, no agent)
leaves Gate only the lanes to declare. The `extendedShards` list (and `CI_NIGHTLY`) still mean the
extended shards this build runs: the stage labels, the wheelhouse visits and the controller's `N/M` read
that, never the declared set.

The controller is `post { always }`: a node of its own that checks out, unstashes every
shard's and lane's results, prints `N/M shards passed`, combines coverage, builds the
reports and publishes them (see [Reports](#reports)).

### The Gate stage

The map's stages are of two kinds. Neither relies on another stage having run on the
same node or workspace.

**Shard stages** are generated from the plan, one per shard, never written by hand: the
Jenkinsfile's `shardBranch` makes a closure for each line `ci/jenkins-plan.sh` printed.
The three selections are `unit`, `component` and `e2e and gate`. The closure's first step opens a stage named by the shard id (`unit-01`,
`component-07`, `e2e-gate-01`) and, inside it and its `catchError`, takes its own `node(<label>)` (through `twoTries`), so
the stage order is the map's and a stage's duration includes its wait for a node. In that node it checks out the build's commit, checks the node's health for the shard's class
(`ci/node-health <class>`, "Node health" below), hands the workspace back to the
agent (`ci/jenkins-reap.sh`), cleans it (`git clean -ffdx`), and runs
`ci/jenkins-lane.sh <id> 30 <image> <limits> -- ci/jenkins-tier.sh shard <id>`: a fresh clone
under `.lanes/<id>/src`, a container as uid 1000, a venv of its own, and that one shard's
modules (`pytest -m "<marker>" -n 4 --dist loadfile`, without `-n` for an e2e-gate shard, which drives
docker). In `finally` it stashes the shard's results: `junit-<id>.xml`, `allure-results-<id>/`,
and the coverage data file `.coverage.<id>`, whose name is unique to the shard.
`pytest-cov` measures with `ci/coveragerc` (branch coverage on, relative file names, so files
from different checkouts combine without a path map) and `COVERAGE_CORE=sysmon`, which coverage
replaces with its default core wherever `sys.monitoring` cannot measure branches (Python before
3.14). The stage's bound is
`SHARD_MINUTES` (30) around checkout and run, inside the node: time spent queued for a node is not
the shard's.

**Lanes** have the same shape with a fixed list (`GATE_LANES`):

| lane | stage timeout | image | limits | command |
|---|---|---|---|---|
| Lint | 15 min | `python:3.12.3` (digest-pinned) | 4 CPUs | `ruff check . --select E9,F63,F7,F821`, then `ci/check_layout.py` and `ci/check_layout.py --collect` (the layout guard's source and collect-only checks) |
| Browser gate | 30 min | browser | 4 CPUs, 16 GB, 4096 pids, 1 GB shm | `pytest -m "e2e and browser and gate"`, then the engine-client Responses proof (below) |

A shard's limits are `--cpus=4 --memory=12g --pids-limit=4096` by default, on the pinned python image
(`python:3.12.3`), with the host docker socket added for an e2e-gate shard (docker-tier
image). The CPUs, the memory and the pytest-xdist worker count (`-n`, 4 by default) are per-shard
inputs: the job parameters `SHARD_CPUS`, `SHARD_MEMORY` and `SHARD_WORKERS`, empty by default, which
the Jenkinsfile hands to the shard stage as environment values. The Jenkinsfile writes no CPU or
memory number on the shard path: it passes `--shard-sizing` and `ci/jenkins-lane.sh` resolves the
values (rejecting anything but a positive integer for CPUs and workers and digits with one of b, k, m,
g for memory), passes `--cpus` and `--memory` to `docker run`, and hands `SHARD_WORKERS` to
`ci/jenkins-tier.sh`, which uses it as `-n`. A small node gives each worker about 1.4 GB, for example
`SHARD_CPUS=2`, `SHARD_WORKERS=2` and `SHARD_MEMORY=2800m`. Keep the worker count at or below the CPU count.
`RALPHD_LANE_DRY_RUN=1` prints the resolved options and the worker count without starting anything
(the lane script's test uses it). No node carries `e2e`, `browser` and `gate` today: the browser gate then collects nothing,
pytest exits 5 and `ci/jenkins-tier.sh browser-gate` says so and passes. Any other
non-zero status, a failure included, fails the lane.

The same lane runs the **engine-client Responses proof**: `tests/component/engine/test_mockmodel_shapes.py`
(`ralphd.harness.codex` over the real `codex` CLI, against mockmodel, so no credential and no model
service). The shard images (`python:3.12.3`) carry no `codex` executable, so that node skips in the
component shard that runs it. The browser image installs the CLI (`ci/browser/Dockerfile`, pinned to
the version `container/Dockerfile` ships), and the lane runs the module with `RALPHD_REQUIRE_CODEX=1`,
which turns a missing executable into a failure of the node (the suite reads the value at start-up,
before the hermetic fixture hides `RALPHD_*` names, see `docs/testing.md`). Then `ci/junit_require.py` reads
`junit-client-proof.xml` and fails the lane unless every node of the module ran and passed, a skip
included. The report of a build therefore holds the passing client node, and a lane image that loses
the client goes red instead of skipping.

Each `ci/jenkins-lane.sh` run makes a fresh `git clone --local
--no-hardlinks` of the build's commit under `.lanes/<lane>/src` (full history,
which several tests read; copied, not hardlinked, because the lane hands its
tree to uid 1000 and a shared pack would then belong to it in the workspace
too, which `fs.protected_hardlinks` stops the next lane from linking), gives that clone
`origin/main` (fetched afresh from `origin` into the workspace, since a branch build's checkout
fetches only its own branch and a local clone carries no remote-tracking ref; tests that
compare with it fail without it), mounts it at the same path inside the container, and runs the
tier as uid 1000 (`ci/jenkins-lane-entry.sh`, `setpriv`; several tests
expect a uid-1000 account, as a ralphd job image has), with the host's docker
group added when the socket is mounted; `ci/jenkins-reap.sh` hands the files
back to the agent's uid. Each container is
labelled with the build and the stage (`BUILD_TAG` carries the stage's id inside a
stage), so an aborted build's containers are removed by the lane's own trap or, at the
latest, by the next reap of that stage's name, and a stage never reaps another stage's
containers on the same host.

### Placement: labels, lock and retry

Agent labels come from parameters, never from a literal in a `node()`:

| parameter | default | what it labels |
|---|---|---|
| `AGENT_LABEL` | empty (`RALPHD_CI_AGENT_LABEL`) | the unit and component shards, lint, Prepare and the controller, and Browser gate when `IMAGE_REGISTRY` is set; empty means the site's `RALPHD_CI_AGENT_LABEL`, else `ralphd-dedicated` |
| `DOCKER_AGENT_LABEL` | empty | the e2e-gate shards (they drive a docker host), the one node Prepare builds the images on, and Browser gate while `IMAGE_REGISTRY` is empty; empty means `AGENT_LABEL` |
| `FALLBACK_AGENT_LABEL` | empty | the label a shard asks for on its one more try after its first try failed (below), without the node that try failed on; empty means the retry asks for the shard's own label again, without that node |
| `EXTENDED_AGENT_LABEL` | empty | the extended shards (below); empty means `DOCKER_AGENT_LABEL`, so a site that sets nothing keeps the old placement |
| `GATE_WORKER_LABEL` | empty (`RALPHD_CI_GATE_WORKER_LABEL`) | extra workers, of any architecture, the gate's unit and component shards and Lint may also run on: each asks for `(<its own label>) \|\| (<workers>)`, so it takes whichever is free first. The e2e-gate shards keep `DOCKER_AGENT_LABEL` (their L2 scenarios ran six times slower on an arm64 worker and timed out) and Browser gate its own label (seven times slower), and Prepare, the controller, the image node and the extended shards placed on `gate` keep theirs. Prepare prepares a wheelhouse on the workers (and on `(<workers>) && <arch>` for each of `GATE_WORKER_ARCHES`), and with a registry the images are published for every architecture that wheelhouse names, so every architecture a gate label spans has both; empty means none |
| `GATE_WORKER_ARCHES` | empty (`RALPHD_CI_GATE_WORKER_ARCHES`) | the architecture agent labels `GATE_WORKER_LABEL` spans when it names agents of several, as `EXTENDED_ARCHES` is for the extended label; empty means the workers are one architecture |
| `EXTENDED_ARCHES` | empty (`RALPHD_CI_EXTENDED_ARCHES`) | the architecture agent labels `EXTENDED_AGENT_LABEL` spans, when it names agents of several (`amd64 arm64`): Prepare prepares a wheelhouse on `(<label>) && <arch>` for each, so a shard on either finds its own; empty means the label names one architecture |
| `LIGHT_LABEL` | empty (`RALPHD_CI_LIGHT_LABEL`) | the agents the `light` shards run on (see "Shard classes"): the unit and component shards and the light extended shards; the fixed lanes (Lint, Browser gate) keep their own labels whatever their class. Empty keeps the label a light shard had without classes: `AGENT_LABEL` with `GATE_WORKER_LABEL` added for a unit or component shard, `AGENT_LABEL` for an extended shard the plan places on `gate`, `EXTENDED_AGENT_LABEL` for one placed on `extended` |
| `DOCKER_LABEL` | empty (`RALPHD_CI_DOCKER_LABEL`) | the agents the `docker` shards run on; empty keeps the label a docker shard had without classes, which follows its plan placement, not its plan: `DOCKER_AGENT_LABEL` for an e2e-gate shard and for an extended shard the plan places on `gate` (the stub-overlay shards), `EXTENDED_AGENT_LABEL` only for an extended shard placed on `extended` (the default) |
| `HEAVY_LABEL` | empty (`RALPHD_CI_HEAVY_LABEL`) | the agents the `heavy` shards run on; empty keeps the label the shard had without classes, by its kind and placement as for the two rows above (a heavy unit or component shard still takes `GATE_WORKER_LABEL` too) |
| `MUTATION_LABEL` | empty (`RALPHD_CI_MUTATION_LABEL`) | the agents the `mutation` shards run on; empty means the heavy class's label: `HEAVY_LABEL`, else the label the extended shards ask for. The gate has no mutation shard: `ralphd/mutation` reads the same setting |
| `EXTENDED_L2_LOCK` | on | whether an extended shard whose modules build an L2 stack takes the per-node `ralphd-l2-<node>` lock; off lets such shards share a node, which only a node with the memory for it should do |
| `ONLY_STAGES` | empty | run only these stages (Prepare always runs): shard ids (`e2e-ext-03`, `unit-02`), selections (`unit`, `component`, `e2e-gate`, `e2e-ext`, `browser-ext`), lane ids (`lint`, `browser-gate`), `arm64-image`, `arm64-worker`, or the groups `gate`, `extended`, `arm64`, `risky`. Naming an extended or arm64 stage turns the full matrix on. With `ARM64_AGENT_LABEL` set, `arm64-image` runs only the arm64 image build, `arm64-worker` only the arm64 worker, and the `arm64` group or an empty selection on a full-matrix build runs both; with the label empty neither runs. A token no stage answers to fails the build in Prepare; empty, or separators only (`" , , "`), is every stage the build runs anyway. A push build carries no parameters, so it is unchanged |
| `ARM64_AGENT_LABEL` | empty | the arm64 image build and the arm64 worker; empty means no arm64 checks |
| `AGENT_WAIT_SCALE` | `1` | the scale of the tests' event-wait bound (60 s times it) on the agents `AGENT_LABEL` selects: one value per agent class, `1` for a fast agent (its bound is never above 60 s), a larger value for a slower class; anything but a positive plain number is `1` |
| `GATE_WORKER_WAIT_SCALE` | empty | the same scale for any shard or lane, gate or extended, whose node matches `GATE_WORKER_LABEL` (the scale belongs to the agent, not the stage); empty means the site's `RALPHD_CI_GATE_WORKER_WAIT_SCALE`, else the scale the extended agents' class gets |
| `DOCKER_AGENT_WAIT_SCALE` | empty | the same scale for the agents `DOCKER_AGENT_LABEL` selects; empty means `AGENT_WAIT_SCALE` |
| `FALLBACK_AGENT_WAIT_SCALE` | empty | the same scale for the agents `FALLBACK_AGENT_LABEL` selects, which a shard retried there takes; empty means `AGENT_WAIT_SCALE`, and a label `DOCKER_AGENT_LABEL` also names keeps `DOCKER_AGENT_WAIT_SCALE` |
| `SHARD_TARGET_SECONDS` | empty | recorded test seconds per shard: the plan is cut again at this target; empty keeps the plan's own cut (about four minutes) |
| `SHARD_COUNT` | empty | an explicit shard count per selection; beats the target |
| `IMAGE_REGISTRY` | empty | the registry the images job publishes the heavy images to and every agent pulls them from (anonymously: this pipeline never pushes); empty means Prepare builds everything on one node, nothing is pushed and the stages that run the images queue on `DOCKER_AGENT_LABEL` |
| `WHEELHOUSE_DIR` | empty | the directory wheelhouses are cached under on each agent, outside the job workspace (every node block removes its workspace when it ends); empty means `.ralphd-wheelhouse` beside the agent's job workspaces |
| `DEPS_PIP_INDEX_URL` | empty (`RALPHD_CI_PIP_INDEX_URL`) | the pip index of the site's dependency cache that the wheelhouse build and the job image builds use while the cache is healthy (see "The dependency cache"); empty means the site's `RALPHD_CI_PIP_INDEX_URL`, else the public index |
| `DEPS_NPM_REGISTRY` | empty (`RALPHD_CI_NPM_REGISTRY`) | the npm registry of that cache, used by the image builds; empty means the site's `RALPHD_CI_NPM_REGISTRY`, else the public registry |
| `DEPS_HEALTH_URL` | empty (`RALPHD_CI_DEPS_HEALTH_URL`) | the URL Prepare asks once to learn whether the cache is up (2xx: yes); empty means the site's `RALPHD_CI_DEPS_HEALTH_URL`, else a configured cache is used unchecked |

**Class labels.** A shard's `class` (see "Shard classes") picks its label: the class's setting (`LIGHT_LABEL`,
`DOCKER_LABEL`, `HEAVY_LABEL`, `MUTATION_LABEL`), a build parameter first and the site's `RALPHD_CI_<name>`
variable second. A class whose setting is empty keeps the label its shards had before the classes existed
(`AGENT_LABEL`, `DOCKER_AGENT_LABEL`, `EXTENDED_AGENT_LABEL`, `GATE_WORKER_LABEL`), so a site that sets none of
the four sees no change in placement. That label follows the shard's placement, not only its plan: a gate shard
takes `DOCKER_AGENT_LABEL` when it drives a docker host and `AGENT_LABEL` (or the gate workers) otherwise; an
extended shard placed on `extended` takes `EXTENDED_AGENT_LABEL`; an extended shard placed on `gate` takes the
gate's own label of its kind, `DOCKER_AGENT_LABEL` for a docker shard and `AGENT_LABEL` otherwise, never
`EXTENDED_AGENT_LABEL` and never the gate workers. The classes label plan shards only: the fixed lanes (Lint,
Browser gate, the full matrix's lanes) keep the labels they always had. A set class label replaces the base label of the shards of that class only;
`GATE_WORKER_LABEL` still joins a light unit or component shard (`(<label>) || (<workers>)`), and Prepare prepares
a wheelhouse on each label that is set. A class label does not move the Prepare image node: without
`IMAGE_REGISTRY` the images live in the daemon of the `DOCKER_AGENT_LABEL` node, so a `docker` class that names
other agents needs `IMAGE_REGISTRY` too. The event-wait scale follows the label, so a class label that is not
`AGENT_LABEL`'s takes `AGENT_WAIT_SCALE` unless the scale parameters name it.

A site points the stages at a pool by setting these (the plan names the label parameter of each
selection: `AGENT_LABEL`, `DOCKER_AGENT_LABEL` for `e2e-gate`, and `EXTENDED_AGENT_LABEL` for the extended plan); nothing about a site is in the
repository. `ci/jenkins-plan.sh` and each shard's own command resolve the plan with the same
`SHARD_*` values (`ci/jenkins-lane.sh` passes them into the container), so every stage agrees on
what `component-07` is.

**The lock.** The global `lock('ralphd-ci')` is gone. The stages that drive a docker host (the
e2e-gate shards, and the extended shards whose modules build an L2 stack) take `lock(resource: 'ralphd-l2-<node name>')` inside their node, one lock per docker
host, so two L2 sessions never share one host's daemon and nothing else waits on it. Unit and
component shards, lint, the browser lanes and the extended shards that build no stack take no lock.

**The IO exclusion.** Each extended selection declares an IO class in `ci/extended-plan.json` (`io`,
checked by `ci/extended_plan.py --check`): `heavy-io` for the docker-host shards, whose sibling
containers and image builds write to the node's disk outside any lane cgroup, and
`latency-sensitive` for the browser shards, whose actionability and font waits time out when the disk
stalls. On any node the two never run side by side, across builds and jobs alike. Each node has
`IO_SLOTS` ephemeral lockable resources, `ralphd-io-<node name>-<n>`. A heavy-io shard takes the one
slot its executor number names, so heavy-io shards still share a node with each other (and with gate
and unit work, which take no slot). A latency-sensitive shard takes every slot at once, so it waits
for the heavy-io shards already on its node, holds new ones off until it is done, and runs one at a
time with other latency-sensitive shards on that node. The slots are taken inside the L2 lock when a
shard has both, never the other way round. A shard waiting on a slot keeps its executor, as with the
L2 lock. The gate's stages are classed by kind: a docker e2e-gate shard is heavy-io and the Browser gate lane latency-sensitive, through the same slots. The unit and
component shards and Lint are `busy` (CPU-heavy): on a gate worker (a node `GATE_WORKER_LABEL` matches, read
from its labels; an expression with other than names, `!`, `&&`, `||` and parentheses counts as a match) a
busy stage holds one slot like a heavy-io one, so an extended browser shard never shares a worker with
gate work; on the gate's own nodes it takes none, so Browser gate still runs beside it there.

**Retry: once more, on another agent, after an infrastructure failure.** One bad agent (a full disk, a broken docker
daemon, a dropped connection, a host too loaded for a test's bound) must not fail the build, and a failing test
must never be run again until it passes. Every node block of the build runs through `twoTries` in the
`Jenkinsfile`, which wraps that block, and nothing else, in the build's one `retry(count: 2)`. A failed first try
is classified on its node, before the node's workspace goes, by `ci/failure_class.py` (below), and the rule is:
**an infrastructure failure runs the block once more, a test failure does not.** A block that fails as a test
failure fails the stage with that failure, on its first try. An abort never retries either (`retry` lets a user's
abort through). The node blocks are:

- each shard and each fixed lane (lint, the browser lanes);
- Prepare's own node, which reads the plans into lists of its own and sets them whole, so a retry never
  doubles a shard;
- each image step's node (`onImageAgent`);
- each other label's wheelhouse visit, inside that visit's bound.

How the second try picks another agent and never waits forever:

1. **The first try** asks for the block's own label (without the nodes the build has excluded, see "A node
   the build keeps out" below). `twoTries` notes the node it was placed on (`NODE_NAME`) as soon as it holds
   it, before the Docker Hub login and anything else runs there (`authNode`'s placed hook), and the first
   line of its error. So a login that runs long never withdraws a node already placed, and an agent lost
   during the login still names its node.
2. **The second try** asks for `<label> && !"<that node>"`, and `&& !"<node>"` for each node the build has
   excluded. A label that is not one plain name is parenthesised first, so `a || b` becomes
   `(a || b) && !"<that node>"`. The node name is quoted as a label expression
   atom, with `\` and `"` escaped. `<label>` is the block's own label, or `FALLBACK_AGENT_LABEL` for a
   shard when that parameter is set, so the exclusion is combined with the fallback label. A fallback
   label has to name agents that carry what the shard needs (a docker host for the e2e-gate shards) and
   agents of an architecture Prepare builds a wheelhouse for: it is one of the stage labels Prepare visits.
3. **The wait is bounded.** Jenkins queues a node request with no matching agent forever, so the second
   try's request is placed within `RETRY_AGENT_MINUTES` (20 minutes) or withdrawn. `placedWithin` bounds the
   placement alone: a watch beside the request (a `parallel` with `failFast`) gives up when no node was
   placed in time, and once a node is placed the block runs under its own bound. The whole try, the locks the
   block takes on that node included, also sits inside `timeout(RETRY_AGENT_MINUTES + <the block's own
   bound>)` (20 minutes on top of the shard's, the lane's, `PREPARE_MINUTES`' 60, `IMAGE_MINUTES`' 120 or
   `OTHER_WHEELHOUSE_MINUTES`' 30).
4. **The fallback.** When no node was placed within `RETRY_AGENT_MINUTES` (the failed agent, and the nodes
   the build excluded, were the only ones of the label), the second try asks for the plain label once more,
   with the same placement bound. That may land on the
   agent that failed, which is better than failing a build an agent that has since recovered could pass.
   When that is not placed either, the build fails with an error naming the stage and both labels.
   A failure on a node the retry did get is that failure: there is no third try.
5. **No retry without a node.** A first try that never got a node (Prepare's wheelhouse visit to a label
   nothing schedules, whose first wait is bounded too) is not retried. A label nothing can place does
   not change by waiting again.

The whole stays bounded. Each try carries its own bound. The second try takes at most two bounds of
`RETRY_AGENT_MINUTES` plus the block's own (one per ask), and the build's 420-minute ceiling still
applies above all of them.

Each try is a fresh node block. The locks (`ralphd-l2-<node>`, the IO slots) are named per node and taken
inside the block, so the second try takes those of its own node. The event-wait scale follows the label
class the try asked for, never the exclusion: `twoTries` hands the body that class (`nodeLabel`), so a
shard retried on `FALLBACK_AGENT_LABEL` takes the fallback class's scale. A stash is made under the same
name on both tries, so the second try's replaces the first's and the stage is listed once
(`stashLane`): the controller reads the second try's results, and a shard records `passed` only from the
try that passed.

**A node the build keeps out.** A node that fails `ci/node-health` (reason `health-check-failed`) or loses its
agent during a stage (reason `agent-lost`, or a node that cannot even run the classifier afterwards) joins the
build's exclusion list (`excludedNodes`), once, with the stage and the reason of the first failure. The list
holds for the rest of the build, not only for that block's retry: every later node request of a `twoTries` block,
a first try as much as a second, asks for `<label> && !"<node>"` for each excluded node. That request is
placed within `RETRY_AGENT_MINUTES` (`placementBound`, `placedWithin`, as a second try's is), and when the
exclusions leave nothing placed in that time it is withdrawn and the try asks for the plain label once,
waiting for it as a first try waits, so the exclusion never makes a label unschedulable for the build. A
second try's request that fails on a node it was placed on names that node, so a lost agent there is
excluded too. Either try names its node from the moment it is placed, before the Docker Hub login, so an agent
lost during the login is excluded as well. Other infrastructure failures (an image pull, a
full disk, lost xdist workers) keep out only the node of their own retry. The controller's reports node and the
Risky paths agent are not `twoTries` blocks and carry no exclusions. `retried.tsv` marks each try whose node
was excluded (`excluded`, its last field), the CI summary lists each excluded node with its reason, and the
build page carries one line naming them.

**A flake stays visible.** A stage that passes only on its second try does not fail the build, but it is
not hidden either. `twoTries` records the stage, the node that failed, the node that passed and the first
try's error in `retriedStages`. The controller then:

- writes `retried.tsv` (every failed try, see below);
- adds a warning line to the build page listing the retried stages, and `retried: <stages>` to the build
  description;
- passes the file to `ci/jenkins-report.sh`, which puts a `retried` count and a **Retried stages** table
  in the CI summary (`ci-summary/retried.tsv`).

A stage that fails on both tries fails the build as before.

**The class of a failed try.** `ci/failure_class.py` reads what the failed try left on its node (the exit status
of the step that failed, the junit files, the tail of the lane's log that `ci/jenkins-lane.sh` keeps in
`.tries/<lane>.log`, and Jenkins' own error text) and prints one line, the class and a reason that starts with
the case that named it. It runs in a throwaway container of `PY_IMAGE` through `ci/jenkins-step.sh`, as the other
tool steps do. The cases:

| class | case | the evidence |
|---|---|---|
| `infrastructure` | `agent-lost` | Jenkins' error text says the node went offline, was removed, or its channel closed (never with `--node-judged`) |
| `infrastructure` | `health-check-failed` | exit status 75, or `node-health: FAIL` (`ci/node-health`) before any test ran; with `--node-judged`, only that line |
| `infrastructure` | `prepare-failed` | Prepare's own node block failed (it runs no test) |
| `infrastructure` | `image-pull-failed` | an image could not be pulled (that block of Prepare, or the pull's own error before any test ran) |
| `infrastructure` | `wheelhouse-failed` | the wheelhouse could not be built, found or installed from (that block of Prepare, or its error before any test ran) |
| `infrastructure` | `xdist-worker-crash` | more xdist workers were lost than `--max-worker-restart` allows (2 in every lane), from more independent causes than the limit, and no test ran past `--timeout`: each different test a worker died under counts once and each worker lost holding no test counts once, and no `test-timeout` record was left. Read from the plugin's `summary` record in the junit (see below) |
| `infrastructure` | `no-junit` | the try ended with no junit at all, or none that parses, or none with a test case, whatever its log says: pytest that never started (a conftest that does not import, an option it refuses, an internal error) writes no junit either, so that try runs once more on another node and fails there again |
| `infrastructure` | `bound-before-tests` | the stage bound fired and no test case had run |
| `infrastructure` | `disk-budget-exceeded` | a mutation shard stopped itself for its disk (the cause its own stop line names: `disk budget exceeded`, see "The mutation job"), or its disk check failed before it started, and no test case failed |
| `infrastructure` | `no-space` | the log says `No space left on device` and no test case failed: the node's disk filled under the step (a result or coverage file that could not be written). A test case that failed with those words in its message (an assertion that quotes them) is a `test-failure`, unless the try is a mutation shard's exit 75 with its own stop line (below), whose cause the shard took from what its pass raised. Quoted text is not wholly inert: the accepted residuals (a failed case's quoted text may change the subclass inside `test`, a quoted test banner may win over a shard's stop line, a forged machine-error line in a test's message may be read as the machine's) are named in "The mutation job" |
| `infrastructure` | `environment-error` | the log names another environment error (`Input/output error`, `Read-only file system`, `Disk quota exceeded`, `Too many open files in system`) and no test case failed: the node's storage failed under the step. A test case that failed with those words in its message is a `test-failure`, with the same exception and residuals as `no-space` |
| `infrastructure` | `name-resolution-failed` | the log carries a failed name lookup (`Temporary failure in name resolution`, `Name or service not known`, `Could not resolve host`, `getaddrinfo ENOTFOUND`, `getaddrinfo EAI_AGAIN`, `nodename nor servname provided`, `Failed to resolve`) and no test case failed (a lint lane included): the node's network failed under the step. A test case that failed with those words in its message is a `test-failure`, a `test-timeout` or `test-crash` is never reread, and a try that would be another infrastructure case keeps that case |
| `infrastructure` | `shard-infrastructure` | a mutation shard stopped on another infrastructure failure of its node (its `mutation.py: infrastructure failure` line, such as the memory-stall watchdog's) and no test case failed. When no test case failed and the log holds that stop line, the last one (the shard prints it as it exits, after everything its tests wrote) decides the case from the cause it names first, and a shard that exited 75 with that line is classed by it before its log is read for anything else (a `+++ Timeout +++` title or `[gwN] node down` lines a test printed or quoted included): `disk budget exceeded` is `disk-budget-exceeded`, `no space left on device` is `no-space`, the other environment errors' words are `environment-error`, anything else `shard-infrastructure`; another line of the log that quotes a different error (a failed case's assertion) does not change the cause the line names, though a quoted test banner in another failed case may win over the stop line (an accepted residual, see "The mutation job") |
| `test` | `test-timeout` | a test ran past `--timeout`: a `test-timeout` record of the session in the junit (a worker that thread-method pytest-timeout ended, however many at once), or a failed test case whose junit message is pytest-timeout's own `Timeout (>Ns) from pytest-timeout.` (its `signal` method), or, only when the try left no session evidence (no junit, as when a thread-method timeout ends a run without xdist, or a lane that did not load the plugin), a log line that is wholly pytest-timeout's `+++ Timeout +++` title around its stack dump, unless the try is a mutation shard's exit 75 with its own stop line (above) or the junit holds a failed test case that is not an xdist crash record: the title is pytest-timeout's only where it took its pytest down (no junit) or its worker (a crash record), so beside an ordinary failed case it is that case's own text (a transcript it compared, what it printed, its message printed whole by the short test summary on CI) and the try is that case's `test-failure` (a failed case's quoted text may still change the subclass inside `test`, an accepted residual named in "The mutation job"; the try stays `test`). Where the junit holds the session's evidence the log is not read for timeouts at all: a warning or a test's output that quotes `+ Timeout +` or `from pytest-timeout` never keeps workers the node lost past the limit from being `infrastructure` |
| `test` | `test-crash` | a worker died running a test and nothing says it was the node: within `--max-worker-restart`, or one test that ends its worker on every run, or a lane that did not load the plugin |
| `test` | `test-failure` | everything else: a failed assertion, a collection error (pytest writes it to the junit as a failed case), a failing lint lane, a step that failed after the tests ran |

**What a lost xdist worker leaves.** Under pytest-timeout's `thread` method a test past `--timeout` writes its
stack dump to the worker's stdout, which xdist discards, and ends its worker with `os._exit(1)`; the junit then
holds a crash record for the test, exactly as for a worker the kernel killed under it. And under `-q` xdist prints
no word about `--max-worker-restart` being exceeded. So the gate's shard step (`ci/jenkins-tier.sh shard`)
loads the pytest plugin `ci/xdist_evidence.py` (`-p ci.xdist_evidence`) with `RALPHD_CI_EVIDENCE_DIR` naming a
directory the step empties first, so that one try's evidence never mixes with another's. The plugin changes no bound: it
reads `--timeout` and `--max-worker-restart` as given. It leaves records, each a JSON object with `v`, `kind` and
`token` (random, the same in every record of one pytest session):

- `test-timeout`: the worker (`gwN`), the test's node id and the bound. A worker appends it to its own file
  under the directory BEFORE the timer dumps and exits, so it is on disk when the worker is gone, and the
  controller attributes it to the worker that went down by that worker's own file, never by text in a log.
- `worker-down`: every worker xdist reports down (not an orderly shutdown), with xdist's own first line of error,
  how many workers have gone down so far, `--max-worker-restart` and whether the count is over it, and how many
  `test-timeout` records that worker left. A worker killed from outside leaves a `worker-down` and no
  `test-timeout`.
- `summary`: the session's end (`down`, `limit`, `exceeded`, `timeouts`). Every session that loads the plugin
  writes one, so a try with no evidence of a loss is told from a try that never loaded the plugin.

The controller process writes each record as a log line, the prefix `ralphd-evidence ` and the object (the
lane's log keeps its tail, `.tries/<lane>.log`), and as a `ralphd.evidence` property of the junit's test suite,
beside `ralphd.evidence.session`, the session's token. The property is the record a test cannot write: a test's
own output reaches the log only inside its failure section, and a line there whose `token` is not the session's
is not this session's. `tests/e2e/test_xdist_evidence_session.py` starts real quiet xdist sessions with `-n 4
--dist loadfile --max-worker-restart=2 --timeout=1`: four tests past the bound at once leave four distinct
`test-timeout` records, four workers killed by a signal leave four `worker-down` records over the limit and no
`test-timeout`, and an assertion whose text is a record leaves nothing. Each session's junit and log are then handed to
`ci/failure_class.py`: four independent kills past the limit are `infrastructure`, timeouts are `test` however many workers
went down with them (also with a kill beside them), workers killed under different tests together with idle workers lost
past the limit are `infrastructure`, and a kill within the limit or one test that ends its worker on every run is a `test`
crash. The same sessions run beside a module whose import warns with pytest-timeout's words, its title line included
(the warnings summary puts it in the log): kills under four tests, and a kill beside idle losses, past the limit stay
`infrastructure`, and four timeouts stay `test`; a `signal`-method timeout fails its test case with pytest-timeout's own
message and is `test`.

The order is the rule, so that a test failure is never disguised as infrastructure: Jenkins' own error text
comes first (a test cannot say the agent was lost); a test that timed out is a `test`; a worker lost under a
test is a `test` unless the evidence says the node lost it (below); any other failed test case is a `test`;
workers that went down running no test, past `--max-worker-restart`, are infrastructure; only when no test case
ran are the markers of a node that failed before the tests (the health check, an image pull, the wheelhouse, a
missing junit, the bound) read, so a failing test that prints "pull access denied" stays a `test`. The lint lane
writes no junit and is told so (`--kind lint`), so a lint finding is a `test`. When the node cannot run the
classifier after a failure (the agent, its docker or its checkout is gone) the try is classed `infrastructure`
with the case `classifier-unavailable`. In the gate, a try that failed outside its block's body (on its node, or
asking for one) is `infrastructure` with the case `agent-lost`, and the gate keeps a node out on either case; the
mutation build tells both from a lost agent Jenkins confirmed and keeps neither node out, and keeps a node out only
for a fault the try established, never for a classifier reason (see "A node the mutation build keeps out").

**Lost workers are classed from the evidence, never from the log's words.** For each test a dead worker was
running, xdist writes a junit error whose whole text is `worker 'gwN' crashed while running '<nodeid>'`; a test's
own failure cannot read exactly that, because its traceback is part of the text. By itself that record cannot say
why the worker died: a test past `--timeout` under the `thread` method and a worker the kernel killed under the
test leave the same record, the same `[gwN] node down` line and the same exit status. The classifier therefore
reads what `ci/xdist_evidence.py` put in the junit, and only the records whose `token` is the junit's
`ralphd.evidence.session`:

- any `test-timeout` record: a test ran past `--timeout`, so the try is `test-timeout`, however many workers it
  took down and even when the junit labels the tests as crashes; a test that timed out is never run again.
- crash records with no `test-timeout` record, when the `summary` says the limit was exceeded, no other test case
  failed and the independent losses outnumber the limit: `xdist-worker-crash`. The independent losses are the
  different tests the workers died under (one test lost on several runs counts once) plus the workers lost
  holding no test (the `summary`'s `down` less the crash records), so two workers lost under two tests beside
  one idle worker lost are three, past a limit of 2. A node that kills workers under tests and idle ones alike
  is the node's fault, and the rerun is on another one. One test that ends its worker on every run, or a loss
  within the limit, stays a `test-crash`.
- no crash record and no failed test case: the `summary`'s `down` against its `limit` (the log's `[gwN] node
  down:` lines only when the lane did not load the plugin).

A lane that did not load the plugin leaves no `summary`, and a crash record there is a `test-crash`. Text a test
prints (`maximum crashed workers reached` in an assertion, say, or a forged evidence line) is no record and never
makes a failed test retry; an abrupt end with no junit at all is `no-junit`, and so is a pytest that stopped
before its junit plugin wrote anything, because a missing junit cannot tell the node's fault from the tree's.

**Every failed try is recorded.** `twoTries` puts each failed try, with its class and reason, in `failedTries`;
the controller writes them to `retried.tsv`, one tab-separated line per failed try: the stage, the node it failed
on, the node the block then passed on (empty when it was not run again, or failed again), the error, the class,
the reason, the try (1 or 2) and `excluded` when that node joined the build's exclusion list. The CI summary's
**Retried stages** table lists every line, with an **Excluded** column and, under it, each excluded node and its
reason once; its `retried` count is the tries that passed on another node.

There is no retry around the Gate stage or a whole lane group. Two node blocks are not retried: the
Arm64 image and Risky paths stages, which keep their declarative `agent { label }`, and the
controller's two post blocks.

**Workspace cleanup.** No agent keeps a build's checkout, venvs, lane directories or reports. Every node
block ends, pass or fail, by removing its job workspace and its `@tmp` sibling (`cleanJobWorkspace`, in
`authNode`'s `finally`): it runs after the block's stash or archive, so nothing it removes is still
needed. Containers write into the workspace as root or the lane's uid, so `ci/jenkins-reap.sh` first
hands the workspace back. It runs with the container labels cleared, so it removes no container that a
parallel stage on the same host still runs. The Arm64 image and Risky paths stage agents clean in their
own `post { cleanup }`. The build's `post { cleanup }` sends the Telegram message first, on a node that
checks out for the commit subject, and that node's workspace is the last one removed.

The cleanup keeps the per-agent caches beside the workspaces: `WHEELHOUSE_DIR`'s default
`.ralphd-wheelhouse`, the Allure CLI cache `.ralphd-allure-tool-cache` (the controller sets
`ALLURE_TOOL_CACHE` there), docker's images and volumes, and every other job's workspace. A cleanup
that cannot finish says so in the log and never fails the build; the next build's reap and `git clean`
still start from a clean checkout.

The gate widens with the agents that carry its labels. `AGENT_LABEL` is the label expression the
unit and component shards ask for, and lint, the controller and Prepare's first node run on it too:
Prepare's reap, the wheelhouse of that agent's architecture and the shard plan run there. Prepare has no stage
agent: it releases that node before it takes a node of another label, so it never holds one executor while it
waits for a second (a two-executor agent would otherwise deadlock it). It then takes nodes of other labels for
two pieces of work, one at a time. `prepareOtherWheelhouses` visits
one node of each other label in `stageLabels()` (`DOCKER_AGENT_LABEL`, `FALLBACK_AGENT_LABEL`
when set, the lanes' labels, and `ARM64_AGENT_LABEL` on a nightly build) and builds a wheelhouse
there when that node's architecture has none yet. The image step takes nodes of the image label (`onImageAgent`:
the site's `RALPHD_CI_IMAGE_AGENT_LABEL`, else `DOCKER_AGENT_LABEL`). `DOCKER_AGENT_LABEL` is the label of a docker-capable agent: the image step and the
e2e-gate shards ask for it (empty means `AGENT_LABEL`). `FALLBACK_AGENT_LABEL` is where a shard
whose first try failed asks on its one more try, so Prepare's wheelhouse visit reaches it too. Each
is a job parameter, so widening is a change of those values on the job, never of a file in the
repository: give `AGENT_LABEL` an expression that matches more
agents or executors, and every shard stage takes a free slot of it at once. No shard takes a
build-wide lock, and the one L2 lock a docker shard takes is per node, so shards on different nodes
never wait on one another. With none of them set the same stages queue on the one default agent and
run as its executors allow.

A shard that gets a slot to itself runs with the CPU and memory budget `--shard-sizing` derives from
the node (see the sizing inputs above), and several unit and component tests hold millisecond-scale
deadlines that miss when stages contend for CPUs, so a node with more than one executor should keep to
a CPU budget of 4 per executor (set `--cpuset-cpus` per executor in `ci/jenkins-lane.sh`'s caller if it
needs the pinning).

`ci/stage_timeline.py <wfapi describe json>` reads the stage timeline of a build
(`<build>/wfapi/describe`), prints each shard stage's start offset, and exits 1 when no two shard
stages ran at the same time. `tests/component/docs/test_gate_concurrency.py` runs it over a checked-in
timeline of two labels with two executors each and over a planted serial one, and asserts that the
checked-in plan has at least 15 gate shards at the default target.

An e2e-gate shard's and an extended shard's sibling containers are started on the agent's Docker, which
is why the checkout sits at the same path inside and outside the lane's container. They tag their
images `ralphd:test-<RALPHD_RUN_ID>` (unique per build and stage) and remove them when they exit; the
job image they build their siblings from starts from the prebuilt `job-base` (see "The image cache").

**Nightly lane:** `main` is built every day at 02:23 (`cron`, on `main` only),
and any build started with the `EXTENDED` parameter (off by default) runs the
same way, plus the extended shards and the Arm64 image stage below. The build description says
"nightly". The six dev-layout cells that once ran here are gone
(`ci/jenkins-devlayout.sh`, its stage and its test module): the install-variant
workers in the Docker lane check what they did (`docs/testing.md`), and a guard
(`tests/unit/test_dev_layout_removal_guard.py`) fails when one of those files
comes back or a lane references it.

**Arm64 image and worker:** the full matrix (a nightly or `EXTENDED` build) also builds
`container/Dockerfile` for `linux/arm64` on an arm64 agent
(`ci/jenkins-arm64-image.sh`), but only when the `ARM64_AGENT_LABEL` parameter
(empty by default) names that agent's label; with it empty the stage does not
run. `container/Dockerfile` maps BuildKit's `TARGETARCH` to the docker static
archive's arch (`x86_64`, `aarch64`) and `ci/browser/Dockerfile` installs Google
Chrome on amd64 and Playwright's Chromium (linked at Chrome's paths) on arm64,
because Google ships no Linux arm64 Chrome; `container/Dockerfile` does the
same for its own browser. The arm64 build appends its checks to the product recipe as one last
`RUN` (the image's dpkg architecture is `arm64`, and its `docker --version` and
`google-chrome --version` run) and discards the result (`--output type=cacheonly`): exporting the
image to a slow arm64 agent's daemon can outlast the step's 30 minute bound by itself, and nothing
reads the image afterwards. A failing check fails the build. The image step and the worker step
each sit in their own `catchError` with their own bound inside it, so an image step that fails or
runs out of time fails the stage and the build, and the worker still runs and reports.

On the same agent the stage then runs a worker (`ci/jenkins-arm64-worker.sh`). Its wheelhouse is the
arm64 one Prepare made for `ARM64_AGENT_LABEL` (next section but three): the stage takes it through
the same lookup as a shard (`wheelhousePath()`) and passes it as `WHEELHOUSE`, and the worker refuses
one that is missing, incomplete, of another lock or of another architecture. It never builds one. It
builds the L2 images its test runs natively on that agent's daemon (`ci/jenkins-images.sh` with
`L2_IMAGE_ROLES` naming the stack's roles and the docker-tier lane, through `ImageSet`, offline from
that wheelhouse; Prepare's image step names none and builds them all), then runs `tests/e2e/test_l2_arm64_worker_docker.py` in the docker-tier lane image
(`ci/jenkins-tier.sh arm64-worker`) with `RALPHD_EXPECT_ARCH=arm64`. The stage inherits Prepare's `IMAGE_REGISTRY`, and a registry-backed `ImageSet` publishes every image for
`linux/amd64` and `linux/arm64` (an arm64 node never builds or emulates amd64: it fails with "not served for
linux/amd64"), so the worker sets `IMAGES_LOCAL=1`: the image step and the lane both drop the registry and the
publish platforms, build into this agent's daemon and use the images from it.
The L2 stack's worker registers
with the controller and finishes a stub job (`happy`), and the test checks the worker container's
architecture is the daemon's and, here, arm64. The module also runs, with no expectation set, in E2E
full on the other agents, so no node of it is ever skipped. With the label empty the stage is
omitted whole and nothing else changes: only the optional arm64 checks are left out.
A pytest exit status of 0 is not proof the worker ran (a collect-only run, a deselected one or one
whose nodes all skip for want of a docker daemon also exits 0), so the tier ends with
`ci/junit_require.py junit-arm64-worker.xml tests/e2e/test_l2_arm64_worker_docker.py`: the lane fails
unless every test function of the module has a passed testcase in that run's JUnit XML.
`tests/unit/test_jenkinsfile_guard.py` evaluates the stage's `when` block for a label set and unset
and reads the stage's steps, the worker script, the tier arm and the test module structurally rather
than by substring. Only the `when` conditions, step wrappers, shell commands and pytest options the
stage needs are modelled, and anything else (an extra condition such as `expression { false }`, an
`if` or `|| true` around a step, an early `exit 0`, a pytest option such as `--collect-only`, `-k`
or `-m`, a skip or an early return in a test) reads as the worker not running, so the guard fails.
The same guard reads the tier's dispatch: `tier` is read once from `$1` and dispatched on once, nothing
before the `case` can exit, return, exec or re-point it, and no arm above `arm64-worker)` has a pattern that
also matches `arm64-worker` (bash runs the first arm that matches, so an empty `arm64-*)` above it would run
instead). Text can still miss a shadow, so `tests/component/docs/test_jenkinsfile_gate_guard_union_arm64.py` also runs
`ci/jenkins-tier.sh arm64-worker` in a scratch tree with stubs that log each call in place of the bound, the
venv's python and `docker`. The tier passes only if it runs the worker module through one bounded pytest
call and then `ci/junit_require.py` on that run's JUnit file, and fails when pytest ran no test, skipped
them or failed.
The same module executes the real `ci/jenkins-arm64-worker.sh` the same way, with recording shims for `uname`,
`ci/jenkins-images.sh` and `ci/jenkins-lane.sh`, and requires one lane call, `arm64-worker 40 <docker-tier image> ...
-- ci/jenkins-tier.sh arm64-worker`, with `RALPHD_EXPECT_ARCH=arm64`. The lane shim records each argument on its
own, so a tier script and tier name passed as one quoted word fail the check. A lane failure must fail the wrapper,
and an agent that is not arm64 or an incomplete wheelhouse must fail it before any lane call. Text cannot see an
early `exec true` or `exit 0` that returns success without the call, so a planted one fails the run. The wrapper
runs in a bare environment, and in the environment the Arm64 image stage gets in an extended branch run and in
main's nightly timer run, each with the wheelhouse cached or stashed and with or without `IMAGE_REGISTRY`. That
environment is derived from the Jenkinsfile: its parameters with the run's `EXTENDED` value and a label, its
`environment` block, the `env.` values Prepare sets, `CI_NIGHTLY=true` (the stage's `when` requires it) and the
variables Jenkins exports, such as `BRANCH_NAME`. Its values are the ones a real stage sees, never placeholders.
`RALPHD_RUN_ID` is the Jenkinsfile's own expression over a Jenkins-format `BUILD_TAG` (`ci-jenkins-ralphd-ci-...`).
`PY_IMAGE` is the pinned image and the lock is a 16-hex hash. The wrapper runs in the agent's job workspace, with
the `WHEELHOUSE` that the real `ci/jenkins-wheelhouse.sh locate` finds there, and the image refs are the ones
ImageSet prints. A bypass that only fires in those runs, or only outside them, fails one of them. So does a bypass
keyed on what a real value looks like, such as `ci-jenkins-*`. The wrapper also may not name a variable of that
environment beyond its inputs (`PY_IMAGE`, `WHEELHOUSE_LOCK`, `WHEELHOUSE`, `RALPHD_RUN_ID`), so a bypass gated on a
value none of the three runs gives, such as a node label, fails too.

The full matrix runs every `e2e` and `browser` test in full. The gate is a subset of it, so the extra
work is the **extended plan**, `ci/extended-plan.json`: the complement of the gate, cut into whole-module
shards from recorded durations, `e2e and not gate and not browser` (`e2e-ext-NN`, which holds the install
variants the gate does not run: `tests/e2e/test_l2_install_variants_docker.py` and
`test_l2_install_variants_matrix_docker.py`) and `browser and not gate` (`browser-ext-NN`). The old serial E2E full and
Browser full lanes are retired (build #61 ran them for about 87 minutes end to end). Extended shards run
in the Gate's one parallel map beside the gate shards, through the same lane wrapper, each in its own container
with the cpus, memory, shm, pids and minutes its selection records in the plan, so a node class changes
them in data. A selection may also record its own `target_seconds`: `browser-ext` cuts at 500 seconds against
the plan's 900, so its modules run side by side. The hub's browser tests are three modules for the same
reason, `tests/e2e/test_browser_hub.py` (the run list and run states; it also holds the harness the other
browser modules import), `test_browser_hub_detail_tasks.py` (tasks, steering, the timeline, the state
documents) and `test_browser_hub_detail_dialogs.py` (artifacts, faults, cost, deleting a run, the
collapsible history), each about 420 to 480 recorded seconds; as one module they were the browser
selection's floor at about 1300. `ci/extended_plan.py` generates the plan (`--build-url` reads a build's JUnit XML for durations)
and prints the shard a stage runs (`--shard <id>`); Prepare reads it through `ci/jenkins-plan.sh "$PY_IMAGE" extended`.
A shard's `l2` flag (its modules build an L2 stack, about 8 to 9 GB of sibling containers) decides whether it takes the
per-node lock. `tests/component/docs/test_extended_plan.py` guards the plan: every e2e and browser node is in
exactly one of the gate and the extended plan and in exactly one shard of it, no module is in both, and a
module that builds a stack is in an `l2` shard. The "N/M shards passed" line, Risky paths and the coverage
merge count the gate and extended shards each once. The extended shards ask for `EXTENDED_AGENT_LABEL`,
unless the plan places them otherwise: a shard's `placement` is a worker class, never a node, either
`extended` (the default) or `gate`, the gate's own label of its kind (`DOCKER_AGENT_LABEL` for a docker shard,
`AGENT_LABEL` otherwise). The plan's top-level `placement` maps a module to its class, a re-cut keeps the map and
never mixes classes in a shard, and the guard rejects an unknown class, a shard that disagrees with its modules'
class and a mapped module in no shard. The docker shards whose modules each build the stub overlay on the job
base are placed on `gate`, where that base is already warm. Also placed on `gate` are
`tests/e2e/test_docker_proxy_images_docker.py` and `tests/e2e/test_docker_proxy_labels_docker.py`; these two
modules are not run on arm64 for now. Prepare prepares the extended label's wheelhouses
(and `EXTENDED_ARCHES`) only while a selected shard still asks for `extended`, so the architectures follow from
the classes in use.
Concurrent shards on one node are bounded by its executors: with the plan's 3 CPUs and 6 GB per shard, 4
executors of 12 cores and 64 GB, or 2 of 8 cores and 16 GB, stay inside the node; the container limits
do not bound sibling containers or `docker build`, which run in the host daemon, hence the lock.

Two limits when the extended shards span several workers. Prepare builds the images on one node, so
workers on other docker daemons need `IMAGE_REGISTRY`, or their shards fail to find an unregistered tag.
And a wheelhouse is per architecture: `prepareOtherWheelhouses` visits one node per label expression, so a
worker of another architecture needs its own prepared wheelhouse (name its label as a stage label).

Shared-daemon safety, as found: a shard's images are tagged `ralphd:test-<RALPHD_RUN_ID>` (unique per build and
stage), so parallel shards never collide on a tag, and each shard removes only its own tags on exit (`trap` in
`ci/jenkins-tier.sh`); `ci/jenkins-reap.sh` runs once at the head of the build, so a shard never reaps a sibling's
containers; L2 stacks take fixed names and ports, so they hold the per-node lock; and a sibling container is
outside the lane container's `--memory`, so the plan's `l2` shards are the memory bound.

`ONLY_STAGES` runs chosen stages alone after Prepare (a shard, a selection, a group); it is how the one
slow shard is re-run without the matrix. The other stages are still declared, each skipped, so the stage
view keeps its columns. Their bounds are the ones the old Docker and Browser lanes had.

**Lane safeguards.** Every pytest lane passes `--max-worker-restart=2` (a
crashing xdist worker is restarted at most twice, then the controller stops
instead of looping) and a per-lane `--timeout=120`, equal to the global
`pyproject.toml` bound and overridden only by a node's own marker; a guard
test (`tests/component/docs/test_lane_flag_guard.py`) fails on a pytest lane in
the `Jenkinsfile` or `ci/jenkins-tier.sh` without either. The `Jenkinsfile`
sets `RALPHD_TEST_WAIT_SCALE` (the scale of the tests' event-wait bound,
`docs/testing.md`) on each try of each shard and lane stage from the agent class
that try's `node()` takes (`AGENT_WAIT_SCALE`, `DOCKER_AGENT_WAIT_SCALE`,
`FALLBACK_AGENT_WAIT_SCALE`, above), never as one pipeline-wide value: a try
asks for its label once, and `twoTries` asks `node()` for that label (without the
first try's node on the retry) and hands the same label to the scale, so a shard
retried on `FALLBACK_AGENT_LABEL` takes the fallback class's scale, not its first
try's. The scale is a function of the label alone (parameters that
name the same label are one class, read docker, then fallback, then agent), and
the lane script passes it into the container.

**Reruns.** No lane reruns a failure: there is no `--reruns` in `pyproject.toml` or in the
`Jenkinsfile`, and a node that fails once fails the lane. The only repeat is a stage that lost
its agent (above), which runs again from its checkout.

**Telegram:** every build posts one message to the homelab notifier through
`notifyTelegram` from the homelab shared library (`@Library('homelab')`), last
in `post { cleanup }` so it carries the final result. Only a red or aborted
build of `main`, or a red nightly, makes a sound; everything else arrives
silently.

### Node health

Each shard stage, gate and extended, runs `ci/node-health <class>` on its node right after the checkout,
before the reap that hands the workspace back (which asks the daemon itself), the `git clean` and the
shard's tests, as one more step of the stage: there is no stage of its own, so the stage list does not
change. The class is the shard's `class` in its plan file (`ci/shard-plan.json`, `ci/extended-plan.json`,
see "Shard classes" below), which each planner's `--emit` line carries to the Jenkinsfile: `light`, `docker` or
`heavy`, and a `heavy` shard checks what a `docker` one does whether or not it drives a docker host. A
shard whose line names no known class fails its stage rather than run a weaker check. A node that cannot run the shard
fails the stage in seconds, with exit status 75 (the infrastructure status the mutation shards use), instead of timing
out an hour in. Every check runs and each failure prints `node-health: FAIL <check>: <reason>`, so the
log names what is wrong. A healthy node prints one `node-health: <check> ok` line per check it ran, and
`node-health: <check> skipped` for one it could not or need not run.
A node that fails it is a node fault: it joins the build's exclusion list and no later node request of the
build asks for it ("A node the build keeps out" under Retry).

| Check | Fails when | Docker and heavy shards | Light shards |
|---|---|---|---|
| `docker` | `docker info` does not exit 0 within `NODE_DOCKER_TIMEOUT` seconds (default 20); at the bound the client is ended (TERM, then KILL) and never waited for, so the check fails on time even when the client ignores TERM | yes | skipped: a light shard never asks the daemon |
| `disk` | the workspace has under `NODE_MIN_DISK_GB` plus `NODE_EXTRA_DISK_GB` free (default 10 GB plus 0); for a docker or heavy shard the docker root directory `docker info` names has too | workspace and docker root | the workspace |
| `memory` | `MemAvailable` in `/proc/meminfo` is under `NODE_MIN_MEM_GB` (default 2 GB) | yes | yes |
| `quota` | dockerd's cgroup, or a parent of it, caps it below one CPU: a quota under its period, in `cpu.max` of cgroup v2 or in `cpu.cfs_quota_us` and `cpu.cfs_period_us` of the v1 hierarchy holding the `cpu` controller | yes | yes |

Disk and memory are compared as measured, never rounded first, so 9.999 GB free fails a 10 GB minimum;
the log shows them rounded down to two decimals. The quota is compared as quota against period, never as
a rounded ratio. dockerd's cgroup is found through its pid file (`/var/run/docker.pid`) and
`/proc/<pid>/cgroup`, in the v2 hierarchy (`0::<path>`) and in the v1 hierarchy whose controller list
holds `cpu` (mounted under `/sys/fs/cgroup/<controllers>` or `/sys/fs/cgroup/cpu`); a hybrid node has
both and both are checked.

The settings are the site's: global environment variables of the Jenkins controller, read by the script
on the agent (`NODE_MIN_DISK_GB`, `NODE_MIN_MEM_GB`, `NODE_DOCKER_TIMEOUT`); a repository default is
never a site value. `NODE_EXTRA_DISK_GB` is not a site setting but the shard's own request: the disk it
holds at its peak, added to the minimum. A mutation shard passes its plan's figure (see "The mutation
job"), so a node with room for the minimum but not for the shard fails in seconds, naming `disk`; the
gate's shards pass none. A docker root the node cannot read (a remote daemon), a dockerd cgroup it cannot
find (a remote or rootless daemon) and a meminfo it cannot read are reported as `skipped`, never as
healthy and never as a failure. The script is a POSIX sh script of the agent contract (`docker`, `df`, `awk`,
`kill`, `read`, `sleep`), driven over fakes by `tests/component/docs/test_node_health.py` with the 20 s bound injected small (a fake
client that ignores TERM included).

## Images and the wheelhouse

Nothing in a shard stage or a lane builds an image or installs from a network. Prepare does both
once per build and the stages take the results.

### The image cache

`ci/jenkins-images.sh` runs in Prepare, through `ci/jenkins-step.sh` in a throwaway container of the pinned
python image as the lane uid, with a docker CLI, the agent's socket (and its group) and a venv made offline
from the wheelhouse, so the agent needs no python. The container builds from a clean checkout of the
commit under test (a clone in a scratch directory the script makes writable for the lane uid), never from
the agent's own workspace.
The CLI is the agent's own when it runs in that image. An agent whose CLI does not (one linked against
another C library, such as a musl-based arm64 host) gets the statically linked CLI and its plugins
copied out of a pinned multi-arch docker CLI image (`DOCKER_CLI_IMAGE` in the script), for its own
architecture, by one container that is removed by its id. The Arm64 stage's worker runs the same script.
The agent's docker config (registry credentials) is passed on only when a probe container, as the lane uid,
can read it. A pool agent runs as another user and keeps its config owner-only, and a config the CLI cannot
open also hides its plugins (`docker build` becomes an unknown command). The CLI also writes into the
directory (`buildx/instances`), so the probe walks the whole tree and requires every directory to be readable,
writable and searchable and every file readable for the lane uid. A config that fails is left out and the step
says so on the console.

A newly added agent pays one cold pull: the first build that lands a lane or extended shard on it pulls
the lane images, the job base and the browser image from scratch, which on a slow agent can take most of
a stage. That is a first-build cost, not a statement about the commit or the agent; pre-pull the current
tags onto a new agent (or let one build warm it) before timing anything on it.

Docker Hub limits anonymous pulls per source address, and the agents of a fleet share a few. Every node of
the build (`authNode`, and `withDockerAuth` around each declarative agent stage's steps) logs in to Docker Hub
with the Jenkins username/password credential the `DOCKER_CREDENTIALS_ID` parameter names (default
`dockerhub-pull`; a pull-only token, kept in Jenkins and never in this repository). The login goes into a
throwaway `DOCKER_CONFIG` beside the node's workspace, never the agent's own `~/.docker`, so the node needs no
setup. `ci/jenkins-images.sh` and `ci/jenkins-lane.sh` pass it on to their containers, the lane's docker CLI
included, and it is removed when the node's work ends. A credential this Jenkins lacks, or a login that fails, is
reported on the console and the node pulls anonymously, as before. An empty parameter turns it off.

Site defaults. A Jenkins that runs more than one docker daemon sets these in its global environment (never in this
repository), so a plain build and an `EXTENDED` build distribute with no parameters; a parameter, when given,
always wins:

- `RALPHD_CI_AGENT_LABEL`, `RALPHD_CI_DOCKER_AGENT_LABEL` and `RALPHD_CI_EXTENDED_AGENT_LABEL`: the defaults of
  `AGENT_LABEL`, `DOCKER_AGENT_LABEL` and `EXTENDED_AGENT_LABEL`.
- `RALPHD_CI_GATE_WORKER_LABEL` and `RALPHD_CI_GATE_WORKER_ARCHES`: the defaults of `GATE_WORKER_LABEL` and
  `GATE_WORKER_ARCHES`, the extra workers the gate's unit and component shards and Lint may also run on (with a registry when they are other
  daemons, like the extended label).
- `RALPHD_CI_IMAGE_REGISTRY`: the default of `IMAGE_REGISTRY`. With a registry, Prepare publishes every image once
  for the architectures the build's stages need and every agent pulls what it lacks, which is what lets the shards run
  on other daemons.
- `RALPHD_CI_IMAGE_AGENT_LABEL`: the node Prepare builds the images on, when only some of the docker agents can
  build images; used unless a `DOCKER_AGENT_LABEL` parameter is given.
- `RALPHD_CI_ARM64_IMAGE_AGENT_LABEL`: the node that builds the arm64 half of each image natively when a build
  needs arm64 (default `arm64 && docker`).
- `RALPHD_CI_PIP_INDEX_URL`, `RALPHD_CI_NPM_REGISTRY` and `RALPHD_CI_DEPS_HEALTH_URL`: the defaults of
  `DEPS_PIP_INDEX_URL`, `DEPS_NPM_REGISTRY` and `DEPS_HEALTH_URL`, a site's dependency cache and the URL that tells
  whether it is up (below, "The dependency cache").
- `RALPHD_CI_IMAGES_JOB`: the absolute path of the images job (below). Required with a registry; no default.
- `RALPHD_CI_REGISTRY_CREDENTIALS_ID`: the username/password credential the images job pushes with
  (`withRegistryPush`, `ci/jenkins-registry-login.sh`), in the half and Merge steps only. Keep it in a credential
  store only the images job can read (its own folder), never one this multibranch pipeline sees: a branch's
  Jenkinsfile could read it. This pipeline never pushes and never logs in to push; every node pulls anonymously.
  The images job stops when the credential is missing or the login fails, instead of pushing anonymously.
It calls `python -m ralphd.testing.l2 images`, which plans these images through `ImageSet`
(`src/ralphd/testing/l2/images.py`) and makes each one present on the agent's daemon:

- the L2 stack roles (`controller`, `worker`, `cli`, `git`) and the six install-variant workers
  (`worker-pipx`, `-pipuser`, `-uvtool`, `-venv`, `-jobimage`, `-selfdev`), each built from the
  tree's wheel;
- `tlsproxy`, the TLS-ending proxy of the distributed TLS scenario (no wheel);
- the two lane images, `lane-browser` (`ci/browser/Dockerfile`) and `lane-docker-tier`
  (`ci/docker-tier/Dockerfile`: Python 3.12 plus the Docker CLI), the directory being the build context;
- the job base, `job-base`: `container/Dockerfile`'s head, its `runtime` stage (system packages, node, the
  agents, the browser), then the `[project] dependencies` of `pyproject.toml` and the tail's pinned installs,
  installed in the recipe's own `pip-packages` stage with its ARGs and copied in (`job_base_recipe`). Its
  context is that derived recipe and the
  dependency list only, so its tag moves with the recipe's head, a pin or the base digest, never with a
  source change: most builds pull it.

The docker tier's modules build the product image `ralphd:test-<RALPHD_RUN_ID>` from `container/Dockerfile`.
With `RALPHD_TEST_JOB_BASE` set (Prepare sets it to the `job-base` ref, `ci/jenkins-lane.sh` passes it on)
the first module of a shard pulls the base and builds only the recipe's tail on it (`job_tail_recipe`: the
`pip-packages` stage and the final stage, with the base standing in for `runtime`, so only ralphd itself is
installed, natively on the shard's node) into
`ralphd:test-<RALPHD_RUN_ID>-job`; every module of the shard tags that as its own base
(`tests/docker_image_share.py`). Before, each of the fourteen modules built the whole recipe: 640 to 1050
seconds of setup per module on an arm64 phone against seconds of test calls. The shard's exit trap removes
the `-job` tag with the others; the pulled base stays on the node for the next build. Without the variable
(a developer's machine) every module builds the whole recipe as before. Two modules still build an image of
their own because the build is their subject: `tests/e2e/test_image_real_build.py` (the derived job image
from a fresh minimal base, the production recipe generator under test) and the L2 install-variant workers
(`ImageSet` roles already, pulled like the rest).

A tag is `l2/<role>:<hash>`, the hash of the whole build context (files and executable bits, a
wheel by its members, so a rebuild with new zip timestamps keeps its tag) and the base image's
digest. The same inputs give the same tag on any host and one changed byte a new one, so an image the
agent's daemon already has is never rebuilt. Without a registry the images live in that daemon and
nothing is pushed. With `IMAGE_REGISTRY` set, only the images job pushes (the heavy images) and an agent without a tag pulls it
(`RALPHD_L2_REGISTRY` carries the value into the stages); the step runs the container with `--network host`, so the
registry's name resolves as it does for the agent (without it the step could not see what the registry already
serves and rebuilt every tag).

### The image job

Every wheel-carrying image is two images: a heavy BASE (the OS, the dependencies from `requirements-*.txt`, the
browser, the JRE) and a thin TOP (`FROM` the base: the wheel with `pip install --no-deps`, and a copy). A base is
tagged by a hash of its own inputs and its pinned base digest, never by the wheel or the source, so it changes
only when a Dockerfile, a requirements file or a pin does. The pinned bases (`PY_BASE` and the variant bases in
`ralphd/testing/l2/images.py`) are digests of the registry's index: nothing moves them automatically, bump a pin
by editing the digest. `container/Dockerfile` names its `FROM` by tag, so `JOB_BASE_FROM_PINS` there gives
`job-base` its digest (the `jobimage` variant's): the images job's halves and its merge run on different
nodes, and a tag each daemon resolved for itself would hash to different `job-base` tags. A build with a
registry refuses an unpinned `FROM`; change the Dockerfile's `FROM` and that pin together. A top is built on the node that needs it, from the pulled base, in seconds (it is never
pushed). The heavy images, which only the images job publishes: every `base-*` role, `git`, `tlsproxy`, the two lane
images and `job-base` (the heavy part of `container/Dockerfile`). `tlsproxy` is Caddy's official image with one
config (`images/tlsproxy.Caddyfile`): it serves `wss://tlsproxy:8443` with a certificate of its own local CA,
made in the container, and passes upgrades to the upstream `TLSPROXY_UPSTREAM` names.

`ci/images.Jenkinsfile` is the site's images job (`RALPHD_CI_IMAGES_JOB`, in a folder of its own so only it reads the push credential): Check (which heavy images the registry lacks
for `PLATFORMS`), then a Build stage with two PARALLEL stages, amd64 and arm64, each on any node matching its
label and each building its half natively (`--half <platform>`, pushed as `<tag>-<arch>`, never emulated), then
Merge (`buildx imagetools create`, no layer moves). Parameters: `REF` (the commit), `ROLES`, `FORCE` (rebuild what
is served), `PLATFORMS`. Triggers: the nightly timer (`H 2 * * *`, from main, skipping what the registry serves),
a run by hand, and Prepare. The labels are site settings (`RALPHD_CI_AMD64_LABEL`,
`RALPHD_CI_ARM64_IMAGE_AGENT_LABEL`, Jenkins environment), never node names in the repository.

Prepare never builds a base. It asks the registry (`images --heavy --check`: `platform=` and a `missing=<role>`
line per heavy image not served for the node's platform and, when an arm64 stage exists, arm64), runs the job
(`RALPHD_CI_IMAGES_JOB`, an absolute job path, no default) and waits when something is missing, holding no
executor, then pulls the bases and builds the tops. The job's stages likewise take one node each and release it
before the next, so neither pipeline waits for an executor it, or the build that started it, already holds. A build with no arm64 consumer asks the job for its own architecture only: the gate
pays nothing for arm64. Without a registry the one node builds everything locally.

The two lane tags are kept in the environment (`BROWSER_IMAGE`, `DOCKER_TIER_IMAGE`)
and a stage reaches an image only by that tag.

Before it builds, the step requires the pinned python image (`PY_IMAGE`, the unit, component and lint
stages' image) to be a multi-architecture index that serves `linux/amd64` and `linux/arm64`
(`ci/py_image_index.py`, which asks the registry with `docker manifest inspect`). A digest of one
architecture's manifest would pull on that architecture only, so an agent of the other one would fail inside
a shard, and a registry that cannot answer fails the step too: unproven means failed. The unit and component
stages therefore run on an arm64 pool and an amd64 agent from the one reference, and an e2e-gate shard finds
its images on its agent's daemon (or pulls them with `IMAGE_REGISTRY`) and never builds.

The step runs once per build, holding one node at a time: Prepare calls it once, outside any node, and each part
of it takes one node of the image label through `onImageAgent` (checked out and cleaned first). When the registry
serves every heavy image, the check, the pulls and the tops share one node. When something is missing, the step
leaves that node, runs the images job and waits for it holding no executor (the job's stages need nodes of the
same labels), then takes a node again to pull. That label is where the docker shards run the images. Without a registry the
browser lanes queue there too, because the images exist only in that one daemon. With
`IMAGE_REGISTRY` set they stay on `AGENT_LABEL` and pull. A label that matches more than one docker
host needs `IMAGE_REGISTRY`: an unregistered tag on another daemon fails its stage, it is never built
there.

A stage never builds: `ci/jenkins-lane.sh` pulls a missing tag from the registry when there is
one and fails the lane otherwise, and it sets `RALPHD_L2_NO_BUILD=1`, which makes the tests' own
`ImageSet` raise for an image that is not on the daemon (naming the tag) instead of building it. The
Jenkinsfile guard (`tests/component/docs/test_jenkinsfile_gate_guard.py`) fails a Prepare that runs a
docker build of its own, runs the image step more than once, holds a node while it may wait on the images
job, a browser
lane off the image label without a registry, a shard stage, lane script or tier arm that builds an image, and a lane that
drops the no-build setting. What the docker-marked tests build as their subject (the product image
`ralphd:test-<RALPHD_RUN_ID>` from `container/Dockerfile`, on the prebuilt `job-base` when
`RALPHD_TEST_JOB_BASE` names one) is theirs: they remove it when they exit, and the shard stage's script
builds nothing.

### The mutation job

`ci/mutation.Jenkinsfile` is the pipeline of the site's mutation job (`ralphd/mutation`, a pipeline job
in the same folder as the images job, with a `BRANCH` parameter that names the branch the Jenkinsfile
is read from). It measures how many of an area's mutants the unit and component tests kill
(docs/testing.md "Mutation testing" says what that means and how to read a result). It is built only
by hand, with `buildWithParameters`; no gate, extended or nightly build starts it, and no stage of
`Jenkinsfile` runs `ci/mutation.py`.

Parameters: `BRANCH`, `SHA` (empty: the tip of `BRANCH`), `AREAS` (areas, or `all`; required), `MODE`
(`sample` or `diff`), `SEED`, `BASE` (`diff`), `BEFORE` (the build number of an earlier build, shown in
the build description), `SHARD_MINUTES` and `SLOWEST_NODE_FACTOR` (below). A job created with only `BRANCH` learns the others from the
Jenkinsfile's first build, which stops in Validate for want of `AREAS`; trigger it again.

The stage list is the same for every build, whatever the parameters: Validate, Prepare, Shards, Merge.

- **Validate** (a node of the site's agent label, `RALPHD_CI_AGENT_LABEL`, else `ralphd-dedicated`, as `agentLabel()` returns it; the light class's setting is not read here) runs `ci/mutation.py validate` on the parameters and fails the
  build naming the first one it cannot serve: an area outside the area table, `MODE=diff` without a
  `BASE`, a `SHARD_MINUTES` that is not a positive number, a `SLOWEST_NODE_FACTOR` under 1, a malformed `SHA`,
  `SEED` or `BEFORE`. It also
  fixes the commit every later node checks out. With `BEFORE`, it copies that build's archived
  `mutation/*.json` (Copy Artifact, from this job, which grants itself that permission in its `options`) and runs `ci/mutation.py before` on them: the commit they
  record, or a refusal naming the area, the missing commit or the sample that does not match.
- **Prepare** (one node of the mutation class, twoTries) makes the mutants of every area in one lane
  container (`ci/jenkins-mutation.sh prepare`): `generate` for each area, one coverage run of the unit and
  component layers whose per-test contexts are every area's test map (`map`), and the shard plan
  (`plan`). That coverage run is traced with branch coverage and a context per test on a node that runs
  eight workers, which takes the repository-scanning tests past the gate's 120 s per-test bound, so
  the Prepare lane runs at a wait scale of 4 (`RALPHD_TEST_WAIT_SCALE`, the one way a slow agent gets
  more time) and every test keeps the bound it states; the mutants' own bound is computed from the clean
  durations. With `BEFORE`, Prepare copies the before build's files again, mounts them read-only into the
  lane, and `generate` takes `--before` that area's file and `--changed-since` its commit (resolved in the
  checkout; a commit it does not hold fails the build, status 2, not retried): every area's mutants are exactly
  the before file's ids, never a sample drawn again, plus, in full, those of the functions changed since. The
  prepared trees are stashed, one per area that has a mutant.
- **Shards** is one stage holding one parallel branch per shard, named by the shard id (`spend-01`,
  `distributed-02`). The shards are branches, not stages, because their number depends on the parameters.
  Each branch is a node of the mutation class, run with twoTries, that checks out the commit, unstashes its
  area's tree and runs its mutants in a lane container (`ci/jenkins-mutation.sh shard`, then
  `ci/mutation.py shard`): the container is the same pinned python image and offline wheelhouse venv as the
  gate's unit and component shards. A shard's bound is twice `SHARD_MINUTES` and half an hour.
  The shard lane runs at a wait scale of 4 (`SHARD_WAIT_SCALE`, set as `RALPHD_TEST_WAIT_SCALE` around the
  lane, so its clean pass and every mutant run inherit it): a shard sizes its children for the whole node,
  and the tests' fixed waits (the hub's 60 s for `ralphctl ui` and its `ralphctl` subprocesses) ran out
  there at scale 1. The scale lengthens the waits and each test's pytest-timeout bound by the same factor,
  so no test states a longer bound; the tree the lane imports is described in docs/testing.md "Mutation
  testing".
  A node runs at most one shard of the build at a time, whatever its executor count: each shard sizes its
  children for the whole node, so a second one would double the load the plan sized. The branches ask for
  the mutation class's label alone, minus the nodes already running a shard of this build, and name no other
  node, so a shard lands on any free node of the class. The shards ask one at a time, in a line
  (`shardAskers`): only the first has a request in the Jenkins queue, it claims the node it is given before
  any other step, and only then does the next ask, without that node. So no two requests of the build are
  placed on one node. A node stays claimed after its shard's block ends until Jenkins has freed the executor
  the block held: Jenkins frees it on its timer pool, which can be after the `node` step has returned, so the shard waits
  `RELEASE_FENCE_SECONDS` (15) with a `sleep`, which runs on that same pool after the release was submitted,
  before it drops the claim (`executorReleased`). A request that was withdrawn, or that left a node it was
  given, waits the same before the next in line asks. So the build never takes a node's second executor,
  not even for a moment. While
  every node of the class runs one, the first in line waits in the queue holding no executor (the rest wait
  for their turn, holding nothing), and its request is asked again each time a shard of the build releases
  its node: a watch beside the request (a `parallel` step with `failFast`, its two branches the request and
  the watch) withdraws it, and the shard goes to the back of the line and asks again without the nodes
  still busy, so a second try that may not take the released node lets the next shard take it. The wait is not a failure and counts against neither the shard's bound (which starts on its node)
  nor the second try's placement bound (which counts only time the request excluded no node of the build).
  The second try on another node (twoTries, `(<label>) && !"<failed node>"`) keeps both rules.
  The class is whatever nodes carry the mutation label when the build runs: the Jenkinsfile and the planner
  name no node and no node count, nothing bounds how many shards run at once but the class's free nodes, and
  a node that joins the label is used by the next build with no change to the tree.
  One build of the job runs at a time (`disableConcurrentBuilds` in the pipeline's `options`): a newer build
  waits in the queue, holding no executor, until the running one ends, so no node runs a shard of each of two
  builds either. That takes no lock and no resource that another job uses. A build holds at most one executor
  of a node at a time: Validate, Prepare, Shards and Merge run one after another, no node block asks
  for a second node, and every node block (a second try's included) ends with the same wait for its
  executor before the build asks for another node.
  Every try of a shard ends with a cleanup on its node (`cleanShard`, `ci/jenkins-shard-clean.sh`), whether
  it passed, failed, timed out or was aborted, and also when its checkout failed or was interrupted: it runs
  in the `finally` around the whole block on the node, the checkout included. It runs after the result is
  stashed, and on a failed try after `ci/failure_class.py` has read the lane's log. It runs the scripts from a
  stash Prepare made of them (`mutation-clean`), unpacked in the node's temporary directory, so it needs no
  checkout. It removes:
  - the lane's containers and docker volumes, by the lane's labels. Its scratch (`ms-*` in the
    container's own temporary directory) goes with the container;
  - the lane workspace `.lanes/mutation-<id>`, which holds the lane's checkout, its venv, the mutant tree and
    the bytecode the runs compiled into it;
  - the unstashed trees (`mutation-prep`), the result copy (`mutation-shards`) and the tries' logs (`.tries`);
  - every lane container an earlier build of this job left on the node, matched by the name
    `ci/jenkins-lane.sh` gives it (`ralphd-ci-<that build's tag>-...`). A build that Jenkins killed outright
    ran no cleanup of its own, and this build's labels never match that build's containers. The job runs one
    build at a time, so a container with another build number belongs to no running build;
  - every other `.lanes/mutation-*` in this job's workspaces on the node, this one and its `@<n>` siblings.
    A build that Jenkins killed outright leaves its lanes in whatever allocation it had, and no later node block
    returns to that allocation to remove them. One shard runs on a node at a time and every node block removes
    its own workspace, so such a lane belongs to no running stage. A lane that a running container still mounts
    (`docker ps --filter volume=<path>`), or one docker cannot answer for, is kept and named all the same. A lane
    the agent's account cannot remove is handed back first by a root container of the pinned image, as
    `ci/jenkins-reap.sh` does for the workspace.

  Then it prints one line: `ralphd shard cleanup: <id> on <node>: <free>G free on the workspace's file system;
  left: none`. Where `none` stands, the line lists instead each `.lanes/mutation-*` still left in this job's
  workspaces on that node. The earlier builds' containers it removed follow after `removed earlier builds'
  containers:`, and the earlier lanes it removed after `removed earlier lanes:`. Anything the cleanup cannot remove is named after `could not remove:`: a path, `container(<name>)`
  for an earlier build's container, or `containers(<label>)` and `volumes(<label>)` when docker still lists one
  under a lane label after the removal (whatever its `rm` answered), or cannot list them. The cleanup never fails the build. The job workspace itself is removed after it, as for every node block.
  Every lane of the build, Prepare's included, also removes its own containers by its labels when its step
  ends, in a `finally` around the step: an abort that Jenkins has to force ends the step before
  `ci/jenkins-lane.sh`'s own trap has removed the container. The workspace cleanup that ends every node block
  reaps with the labels cleared and removes no container.
- **Merge** (a node of the site's agent label, `RALPHD_CI_AGENT_LABEL`, else `ralphd-dedicated`, as `agentLabel()` returns it; the light class's setting is not read here) merges each area's shard results into `mutation/<area>.json`
  (`ci/mutation.py finalize`, which records the commit) and archives them with the plan. With `BEFORE` it
  fetches the before build's files again and `finalize` also compares each area with its before file (the
  paired check: docs/testing.md "The paired check with `BEFORE`"), writing the comparison, with the separate
  section of the changed functions, into the archived file. An area that fails (exit 1) or is refused (exit 2)
  does not stop the other areas: every file is archived, then the build fails naming the areas.

Shard sizing is the planner's (`ci/mutation.py plan`, `ci/mutation-plan.json`): each area is packed into
the fewest shards whose expected time fits `SHARD_MINUTES` on the slowest node of the class, and never into a shard whose mutant phase is
under three times its setup (mutmut's clean pass of the shard's covering tests), unless the whole area
is smaller (then it is one shard). Prepare has mapped every area, so each shard is a contiguous slice of
its area's manifest and its setup is the seconds of its own runnable mutants' covering tests, the set its
clean pass runs, never the whole area's: splitting an area does not repeat the area's whole clean pass in
every shard. The planner tries every cut of the manifest, not only the most even one, so it takes the
fewest slices that hold both rules whenever any split does. A mutant costs the area's measured seconds per
mutant when `ci/mutation-plan.json` has one (an entry with the measured setup too sizes the area alone,
with that setup on every shard), else the figure from its covering tests: their seconds plus a run's own overhead, over the six children a shard runs at most (every
mutant charged as a survivor; [Testing](testing.md#triggering-a-build) states the model). The manifest and its sampled ids are the
same however the area is split. A test's seconds are the tree's: its module's recorded seconds in
`ci/shard-plan.json` over the module's tests in Prepare's coverage run (a count), and a shard's setup is those
seconds times `SETUP_CALIBRATION` (0.882 in `ci/mutation.py`): the recorded seconds are the gate's, run in
parallel workers, and the ratio is the largest measured clean pass over recorded seconds among the shards the
spend runs measured, so no measured shard's clean pass is above its estimate. Only the setup is scaled; seconds
per mutant, `SHARD_MINUTES`, the 3x rule and the shard's bound (twice the target plus half an hour) are not. The test map supplies
only which tests cover which function, never the seconds it timed on Prepare's node, so the same tree and
parameters plan the same shards whichever node ran Prepare. The plan's figures are those of the node they
were measured on (a measured entry's shard node, the gate for recorded seconds); the
slowest node of the class may run a shard several times as long. `SLOWEST_NODE_FACTOR` (a build parameter,
else the site's `RALPHD_CI_MUTATION_SLOWEST_FACTOR`, else 1; at least 1) is that ratio, a site setting, never
a node name and never measured on the node Prepare runs on: the planner charges every setup, test and mutant
second that many times over (`plan --slowest-node-factor`), so every shard fits `SHARD_MINUTES` on whichever
node of the class it lands, and an area that a fast node runs as one shard becomes several smaller ones. The
plan records the factor it used (`slowest_node_factor`). A target at which no split holds is refused with the least target
that would, in Prepare; it is a parameter error, so it is not retried. Inside a shard the mutation run sets
its own limits and never takes them by hand: mutmut's children are the node's memory (the cgroup limit, else
`MemAvailable`) times 0.8 over the area's peak child memory, clamped to 1-6 (the plan's recorded figure; an
area with none is sized by the peak of the shard's own clean pass, and only without either by the stated
2.5 GB; the shard prints one `mutation.py: shard:` line with the children, memory, child size and where each
came from). The clean-pass peak is an estimate of a mutant's run, not a bound: a mutant's code can use
more memory than the unmutated code. So the result's `peak_child_rss_gb` is the peak over the clean pass
and every mutant's run, which `plan --from` records as the area's figure for later builds; a mutant run
the kernel kills for memory ends by a signal and is `suspicious`, never a kill; and memory pressure trips
the memory-stall watchdog. Each test runs under a bound of four times the slowest clean-pass duration of the
shard's tests, between 10 s and 120 s (the gate's `--timeout=120` does not change). When the node's memory
pressure (`/proc/pressure/memory`, `full avg10`) stays at or above 50 % for three samples ten seconds
apart, the shard stops with exit status 75, which is an infrastructure failure: twoTries runs it once
more on another node.

**A shard's disk.** A mutant run's tests write temporary files, and the distributed and container tests copy
build contexts of hundreds of MB into theirs. pytest keeps all of a session's `tmp_path` directories (and the
last three sessions' besides), so a run that maps a hundred tests held gigabytes, in the lane container's
`/tmp`: its writable layer, on the node's docker root, outside the Jenkins workspace and every bind mount, and
released only when the container is removed. Six children at once filled a shared node. The shard now bounds
what it holds:

- every mutant run has its own directory under the shard's scratch (its `TMPDIR`, and its log), and runs
  pytest with `tmp_path_retention_policy=failed`, which removes a passing test's directory when the test ends. A
  run holds the test it is running, and under `-x` the one that failed. The directory is removed the moment
  the run's outcome is recorded, and the clean pass's the moment it ends. What stays per mutant is its id and
  outcome. So a shard holds its prepared tree plus at most `max_children` runs' scratch, and that does not grow
  with its mutants. A run whose scratch passes 2 GiB is writing without end: it is killed with its process
  group and is a `timeout`. The scratch is looked at while the run goes and once more when it exits, so a run
  that wrote past 2 GiB and exited between two looks is a `timeout` too, whatever its exit status. The run's
  log stays in its directory until the outcome is recorded, so what a run writes to its output counts exactly
  as what it writes to its `TMPDIR`, at the look at its exit and at the shard's look as it ends.
- the shard compiles its prepared tree once before the clean pass (`warm_bytecode`) and keeps the bytecode in the
  tree's own `__pycache__`, about 25 MB for the hub, whatever `PYTHONDONTWRITEBYTECODE` the step exports. The tree
  holds every mutant of an area's files, so a source of about 30 MB takes more than a minute to compile, and
  without the cache every `ralphctl` a test starts and every mutant's pytest compiled it again, which is
  longer than the per-test bound.
- the plan states the peak: each shard line and each area of the plan carries `peak_disk_gb`
  (`ci/mutation-plan.json`'s `peak_disk_gb`, which `plan --from` writes from a build's measured peak with 1.5
  times headroom, rounded up to 0.1 GB; an archive with no peak leaves the area's existing figure in the plan,
  and an area with none uses the stated fallback of 6 GB). `merge` keeps the biggest peak of an area's shards
  in the area result, so the next `plan --from` has it. A shard measures its worst case as the
  prepared tree plus every child on a run as big as the biggest it saw (the result's `measured.peak_disk_gb`,
  with the sampled peak and the biggest run in `disk`). The fallback is that figure for the biggest run measured
  so far, one test of 0.64 GiB (a container build context copied into `tmp_path`), with the headroom. Before anything runs, the shard's branch
  runs `ci/node-health heavy` with that figure as `NODE_EXTRA_DISK_GB` (a step of the branch, not a stage), and
  the shard itself looks again before its clean pass: the workspace's file system and the scratch's must have
  the peak and 5 GiB free.
- the scratch is `ms-<hash of the area directory>` in the system's temporary directory (`default_scratch` in
  `ci/mutation.py`), never inside the checkout. A `TMPDIR` inside the checkout made the covering tests that ask
  whether a workspace is a git work tree see the checkout's repository, and a lane's checkout path plus pytest's
  own directories is longer than a unix socket path can be (108 bytes), so those tests failed in the clean pass
  though they pass in the gate. Under `/tmp` they run where the gate runs them; the disk watch measures the free
  space of that file system as well as the workspace's.
- while it runs, the shard looks at its disk every 15 s (the progress line's interval is 60 s), and again as
  each mutant run ends, with that run's scratch still in place. It stops when the free space of the
  workspace's or the scratch's file system falls under 5 GiB, or when what it holds passes the plan's peak. When the look at a
  run's end finds this, that run is not scored either. On a stop it ends its children, removes their scratch, writes no result, prints one line
  `mutation.py: infrastructure failure: disk budget exceeded: ...` with the free space, the floor, what it holds
  and the budget, and exits 75, the status of the memory stall: a clean pass whose own test cases failed is 3 and a
  refused request 2.
  A full disk found anywhere else (the result, the clean pass) ends the same way with
  `mutation.py: infrastructure failure: no space left on device`, and another environment error (an I/O error, a
  read-only file system, a quota, the system's file table) with its own words in the same line. The clean pass's
  output reaches the console through a pipe whose tail the shard keeps in memory, so a clean pass that died of a
  full disk before it wrote its junit is still read as infrastructure, never as a suite that is not clean. A
  clean pass that fails with no environment error of its own is a suite that is not clean. What the failed test
  cases raised decides, never the words of their reports: the clean pass's pytest loads
  `ci/pytest_plugins/ralphd_failure_evidence.py`, which writes, for each failure, the type of the exception pytest
  was handed (and of the ones it chains to: its cause, its context, an exception group's members) and, for an
  `OSError`, its errno and `strerror`, to `clean-junit.xml.evidence.jsonl` before pytest renders anything. A failure
  an `xfail` marker matches is recorded too, though pytest then exits 0: a typed environment `OSError`
  (`ENOSPC` included) anywhere in that failure's exception chain or group is read from that file whatever the exit
  status says, so a clean pass that exits 0 with one in it is infrastructure (exit status 75), and a mutant run that
  does (typed `ENOSPC` in a matching `xfail`, pytest exiting 0) is `infrastructure`, never a survivor or a killed mutant. The
  machine failed the pass when one of those is an `OSError` of the environment errnos with the C library's own words;
  an assertion, `pytest.fail` or any other exception that only quotes `OSError: [Errno 5] Input/output error`, on one
  line or many, is the test's failure, and so is a test's fake `OSError` with words of its own. One residual is accepted: a forged machine-error line that a failed test prints itself (in its `Captured` section, or to the output outside pytest's reports) may still be read as infrastructure evidence; the text of its assertion or exception message never is once the evidence file exists, because the reports are not read then (below). Its junit is read as XML
  (`junit_failures`) for the case ids and their messages only, which are never read for an errno. The evidence file
  exists once pytest started: pytest's failure reports in the output are not read at all then (only a program's
  diagnostic printed outside them or in a `Captured` section is), and a child that died before pytest ran has no
  reports. A genuinely full disk is also found by the free space the pass left (below 256 MiB).
  When the junit holds failed cases, the shard prints one line naming how many failed, the first
  three case ids and the first line of each one's message, and exits 3; a pass that failed with no failed case in
  its junit is a refused request (exit status 2, not run again).
- a mutant run that fails (any exit status, or killed; a typed environment `OSError` in a failure an `xfail` marker matches fails it even when pytest exits 0) by an environment error, or that
  leaves less than 256 MiB free on its scratch's file system, says nothing about its mutant, whether or not it
  also passed its 2 GiB or its time: this is read before the `timeout`. What failed it is read the way the clean pass
  reads its own (above), from the exceptions, never from the words of a report: each mutant run's pytest loads
  `ci/pytest_plugins/ralphd_failure_evidence.py` and writes, for each failure in setup, call or teardown, the
  exception pytest was handed and every exception it chains to (its cause, its context) or groups (the members of an
  exception group, which is how pytest reports two teardown fixtures that both failed: the `| OSError:` lines; a
  test's own error that merely has a field named `exceptions`, `None` or anything else, is not a group, and its cause
  and context are still followed), by
  type and, for an `OSError`, errno and `strerror`, to `log.evidence.jsonl` in the run's scratch (`ci/mutation.py run`,
  one mutant with no scratch, writes it beside its temporary log and reads it before both are removed, so it decides the
  run the same way). `typed_environment_error` reads
  it: an `OSError` of the environment errnos (`ENOSPC`, `EDQUOT`, `EIO`, `EROFS`, `ENFILE`) with the C library's own words
  anywhere in those exceptions is the machine's own failure, so a kill the run would otherwise have been is not one.
  This holds for a failure an `xfail` marker matches as well: typed `ENOSPC` there makes the run `infrastructure` even
  though pytest exits 0, for the clean pass and for mutant scoring alike.
  When the evidence file exists, pytest's failure reports in the output are not read at all (only a program's diagnostic
  printed outside them or in a `Captured` section is, line by line, as `dd: error writing '...': No space left on
  device`); a run that wrote none (a child that died before pytest ran, a command that is not pytest) is read from its
  output by structure, as the clean pass reads a child that died before pytest ran: in a failure's traceback only the
  first `E` line of each block (the exception raised) can name the machine's error, the short test summary (from its
  `short test summary info` title to the last final count line) is not read, and a `Captured` section and output outside
  any report are read line by line (the `FAILURES` and `ERRORS` sections are the reports, so under `--tb=line`, which prints
  no per-test header, the later lines of a message are the test's too; under `--tb=no` nothing is printed to read). An
  assertion, `pytest.fail` or any other exception that only quotes `OSError: [Errno 5]
  Input/output error` or a full disk (its message, a later line of a multi-line message, a diff, a traceback's source
  line, pytest's short test summary), a test's fake `OSError` with words of its own and a mutant's own `OSError` such as
  a missing file are the test's failure: a kill. The same residual as the clean pass's is accepted: a forged
  machine-error line printed by the test itself may still be read as evidence. Such a run is `suspicious` in the
  result, never killed or survived, listed under `infrastructure`, and left out of the score.

`ci/failure_class.py` classes the stop as `infrastructure` / `disk-budget-exceeded`, a log with `No space left
on device` and no failed test case as `infrastructure` / `no-space`, and a log with another environment error
(`Input/output error`, `Read-only file system`, `Disk quota exceeded`, `Too many open files in system`) and no
failed test case as `infrastructure` / `environment-error`; a test case that failed with those words in its
message is still a `test-failure`, within the residuals named below and above. A shard that stopped prints one stop line as it exits, after everything its
tests wrote, and the last such line decides the case by the cause it names (`input/output error` is
`environment-error` and `no space left on device` is `no-space`), so the audit reason of a clean pass the machine's
I/O error stopped is `environment-error` even when another failed case's assertion quotes a full disk. A shard
that exits 75 with that line is classed by it before its log is read for anything else, so a whole `+++ Timeout
+++` title or xdist's `[gwN] node down` lines that another case printed or compared are not read ahead of it: a
genuinely full disk beside them is `infrastructure` / `no-space`, run again on another node, with that reason in
`retried.tsv` and in the build's summary alike. Two residuals are accepted: (a) a failed case's own quoted text (a
`+++ Timeout +++` banner, an errno line, a `FAILED` line, a saved transcript) may change the subclass inside `test`
(`test-timeout` or `test-failure`), while the try stays `test`, is not run again and keeps no node out; (b) in a pass
that genuinely stops on infrastructure (its own stop line, exit 75), a quoted test banner in another failed case may
win over the stop line.

The mutation job classifies a failed try on its node, as the gate does (`ci/failure_class.py`, through
`ci/jenkins-step.sh`; the lane's log is in `.tries`), and runs a failed first try once more on another agent
unless it is a test failure, except a node block that fails because the tools refused the request (exit status
2), which fails the same way on every node. A shard that exits 3 (its clean pass had failed test cases) is given
the pass's junit (`.lanes/*/src/mutation/*/clean-junit.xml`, the lane's own tree), so it is a `test` / `test-failure`
whose reason names the failed cases and what each said (`N of M test cases failed (<case> - <message>; ...)`),
from the failed cases' own results, not from what their messages quote (the accepted residuals are named above): it is not run again, its node is not excluded, and `retried.tsv` and the summary carry
that reason. The clean pass's residual (above) is the one accepted here: a forged machine-error line a failed test prints itself may still be read as infrastructure evidence, never the text of its assertion or exception message once the evidence file exists. The junit is given for that status only: a clean pass that ended by a full disk exits 75 and stays
`infrastructure`, with the case its own stop line names (residual (b) above is the one exception). An abort is never retried. The `ralphd retry:` line names the node
that failed, the class and the reason (`disk-budget-exceeded`, `no-space`, a memory stall, a lost agent), and a
block that passes only on its second try is listed in the build's log with them.

**A node the mutation build keeps out.** Only an established node fault keeps a node out, and the try itself
establishes it, never the classifier's reading of its text (`nodeFault`): a shard whose own `ci/node-health` step
found the node unhealthy (exit status 75 of that step, which fails the try with `ralphd health-check-failed:`;
reason `health-check-failed`) or a try whose agent Jenkins judged lost (`ralphd agent-lost:`, reason `agent-lost`)
puts its node on the build's exclusion list (`excludedNodes`, `excludeNode`), once, with the stage and the first
reason. The classifier is run with `--node-judged`, so no error text makes a try `agent-lost` and exit status 75
alone (a memory stall's too) makes none `health-check-failed`. Every other retryable failure is run again on
another node and keeps its own class and reason on the record, but its node stays in the build's later requests:
an ordinary error whose text names a contact or an offline agent (`Cannot contact artifact storage`), a shard that
stopped on a memory stall after its health check passed (`shard-infrastructure`), a try that failed outside its
block's body (a checkout the upstream refused, a failed placement) without Jenkins judging its agent lost
(`infrastructure`, reason `node-request-failed`), and a try whose classifier could not be launched afterwards (its
image pull refused, a registry answering 503, the step failing) or printed no class (`infrastructure`, reason
`classifier-unavailable`), since none of them shows the node at fault. A classifier reason that names a node fault
the try did not establish is recorded as `unconfirmed-node-fault:` followed by the classifier's words, and
excludes nothing. The classifier is not the try's body: an abort or a bound that ran out under it stays the
abort of the try (recorded as `aborted`, never run again, no node excluded), and an agent lost under it is the
lost agent of the block (`agent-lost`, its node excluded), not a classifier that could not run. Whether an agent was
lost is Jenkins' own judgement: a node removed under a running block interrupts it the way an abort does, with a
cause a sandboxed pipeline cannot read, so every node request runs inside `judgedAgentLoss`, where the `retry`
step's `agent()` condition tells a removed node, an agent gone offline or a closed channel from an abort, a
timeout or a failFast. The step never runs the block twice: the block fails with `ralphd agent-lost:`, and the try
is an `agent-lost` infrastructure failure, run again on another node, never an `aborted` one. The list holds for
the rest of the build, not only for the retry of the shard that failed: every later request of the build asks
without the excluded nodes. A shard's request (`shardNode`) reads the list when it asks, after it has waited its
turn (`freeShardLabel`), so a shard that was queued when the node failed asks without it; a request already
queued asks again when a node is excluded (the same trigger as a released node), and a node it was given that was
excluded since is left at once. Every other request, Validate's, Prepare's, Merge's and the `post` step's record
(`keptOutNode`), asks for its label minus the excluded nodes too. A lost agent counts in whichever stage it
happens: Validate, Merge and the record are no `twoTries` blocks, so each runs through `keptOutBlock`, which takes
a block whose agent Jenkins lost for a failed try like a shard's (recorded as `agent-lost`, its node excluded) and
runs the block once more from the start, outside the exclusions; a second lost agent is recorded too and fails
the block. Any other failure of either try (a failed step, a refused request, an abort or a bound that ran out) is
recorded before its error goes on, with its node, its try, its class and its reason, and is not run again.
An agent lost while a helper that logs its own errors runs on the block's node (the cleanups `cleanJobWorkspace`
and a shard's `cleanShard`, the Docker Hub login, the dependency-cache health check) is the same lost agent. What
counts as a lost agent is the `agent()` condition's to say, never a list of exception classes kept in the
pipeline: `agentTakes` asks the condition about the error and each of its causes (`lostAgentIn`), so an agent
gone offline, a closed channel, an end of stream, a removed node or a node context the block no longer has all
count. `passOnAgentOrAbort` hands the one the condition took on as the failure of the block, where
`judgedAgentLoss` takes it, so it is recorded as `agent-lost`, its node is excluded and the block runs again,
whether the block's body passed or not. An ordinary error of such a helper (a file system that cannot be emptied,
a script that fails, a registry that refuses the login) is logged and the build goes on: it fails no block and
excludes no node. When the exclusions leave nothing placed within
`RETRY_AGENT_MINUTES` (for a shard counted, as the second try's placement bound is, only while the build runs no
other shard), the request is withdrawn (`nodeWithin` for the others) and the block asks for the plain label once,
so a build never waits on a label its own exclusions emptied. Other infrastructure failures (a full disk, a
memory stall, the disk budget) keep out only the node of their own retry.

**Every failed try is recorded.** Every try of a node block runs through one helper, `recordedTry`: `twoTries`'
two tries of Prepare and the shards, and `keptOutBlock`'s of Validate, Merge and the record. Whatever a try fails
with, in its body, on its node or in its node request, `recordedTry` records it (`recordFailedTry`) before the
error goes on. That record holds the node, the try, the class and the reason, and the node joins the build's
exclusions when the try established its fault (a lost agent Jenkins judged, the shard's failed health step). A helper on the node that logs its own errors (the cleanups, the Docker Hub
login, the dependency-cache health check) hands a lost agent on, so the lost agent ends the try there too.
`twoTries` puts each failed try in `failedTries` with its class and reason,
whether or not the block ran again and whether or not the second try passed: the class is the classifier's
(`infrastructure` or `test`), `infrastructure` with reason `agent-lost` for a try whose agent Jenkins lost,
`infrastructure` with reason `health-check-failed` for a shard whose own `ci/node-health` step failed,
`unconfirmed-node-fault:` before a classifier reason that names a node fault the try did not establish,
`infrastructure` with reason `node-request-failed` for a try that failed outside its body without a lost agent
(its node stays in the build),
`refused` for a request the tools refused, or `aborted` for an abort or a bound that ran out; `keptOutBlock`
puts every failed try of Validate, Merge or the record there the same way: a lost agent as above, and any other
failure with class `failed` (reason `block-failed`: the block failed on its node for a reason other than its
agent), `refused` or `aborted`, none of which excludes its node. A second try names its node in the first try's
line as soon as it holds it, and takes it back if it fails. The pipeline's `post` step
(`reportRetries`) runs whatever stage ended the build, so a shard that fails the build in Shards is on the record
too. It writes `retried.tsv` first, one tab-separated line per failed try (the stage, the node it failed on, the
node the block then passed on, empty when it was not run again or failed again, the error, the class, the reason,
the try (1 or 2) and `excluded` when that node joined the exclusion list), archives it with the build's other
results, and then names the failed tries, each excluded node with its stage and reason, and each block that passed
only on its second try in the build's log, description and summary. A record whose own agent was lost is a line of
the file it then writes on another node, and of the report. A try of the record can also fail after the file it
archived was written (its cleanup loses the agent once the archive is done) or before any file was archived (the
archive itself fails). The archived file then differs from the record of every failed try (`recordArchived`
against `retriedLines`), so the record is published once more as `record-again` (`publishRecord`). That request
keeps out every node a try of the record or of `record-again` failed on, as well as the build's exclusions. It
joins none of them to the exclusions and falls back to the plain label as the other requests do. The file it
archives holds every failed try before it, the record's own included. A `record-again` that fails in turn leaves
the archived file short again, so the record is published once more for as long as the file is short and the last
publication failed on a node no earlier one kept out (`recordMayPublishAgain`). Each node of the label fails it at
most once, so the publications end. They also stop after an abort, or a publication that ran past its bound. A
`record-again` runs no test and is not a second try of a failed block. The failure of the last publication is in
the build's log, description and summary only, because no file can hold the failure of its own publication.

A try names its node before anything else runs on it, so a checkout that fails there (a workspace an earlier
build left that Jenkins' own clean cannot empty, such as a directory a test made unreadable) is retried on
another node like any other infrastructure failure. Before the checkout, a node whose workspace is not empty
has it handed back and made owner-accessible (`chown`, `chmod -R u+rwX`) in a root container of the pinned
image, as `ci/jenkins-reap.sh` does after the checkout; a node new to the job pulls nothing for it.

Site settings (Jenkins environment; each of the first two is also a build parameter, empty falling back to
the setting):

- `RALPHD_CI_MUTATION_LABEL`: the label of the mutation class, where Prepare and every shard run. When it is
  empty, the heavy label.
- `RALPHD_CI_HEAVY_LABEL`: the heavy label the mutation class falls back to. When it is empty too, the label the
  extended shards ask for (`EXTENDED_AGENT_LABEL`, else the docker agents, else `AGENT_LABEL`).
- `RALPHD_CI_MUTATION_SHARD_MINUTES`: the default of `SHARD_MINUTES`; 120 when unset.
- the agent, dependency-cache and Docker Hub login settings of the gate apply as they do there
  (`RALPHD_CI_AGENT_LABEL` for Validate and Merge; `RALPHD_CI_PIP_INDEX_URL`, `RALPHD_CI_NPM_REGISTRY`,
  `RALPHD_CI_DEPS_HEALTH_URL`; the pull-only `DOCKER_CREDENTIALS_ID`).

The labels are site settings, never node names in the repository. A mutation shard is long (tens of minutes
to hours) and loads a node's memory, so a site points the mutation class at nodes of its own: hour-long
shards then never queue in front of gate shards.

### The wheelhouse

`ci/wheelhouse.py` builds every dependency of the gate's venvs as a wheel, once per
dependency-lock hash and architecture. There is no lock file in the repository: the lock is the
sorted set of requirement strings in `pyproject.toml` (dependencies, the `dev` extra, the
build-system requires) plus what the gate adds (`coverage`, `pytest-cov`, `editables`, and `mutmut`, pinned to 3.8.1 for
`ci/mutation.py`), and the hash is
16 hex digits of that set and the interpreter's major.minor. A version bump or any other edit
leaves it alone, a changed requirement gives a new one. The directory is
`<lock hash>-<architecture>` under `WHEELHOUSE_DIR`, written to a temporary directory and renamed,
with a `.complete` marker last. Mode rule: the wheelhouse directory and its subdirectories carry the
`0o555` bits and its files the `0o444` bits (read for everyone, directories enterable), because the
lane installs from it as uid 1000 (`ci/jenkins-lane-entry.sh`), which on some agents is not the agent's
user that built it, and `mkdtemp` and a restrictive umask write owner-only. `build` applies the rule
before the rename and `locate` applies it to a complete wheelhouse that is not yet readable by everyone
(a cached or unstashed one written before) before it prints its path. Only the wheelhouse tree changes
mode: its sibling wheelhouses, the directory they live under and that directory's parent keep theirs.
A lane that still cannot read the `.complete` marker (a tree delivered some other way) makes
`ci/wheelhouse.py install` exit with one line naming the marker path and the uid it runs as, not a
traceback.

Prepare builds it (`ci/jenkins-wheelhouse.sh build`, through `ci/jenkins-step.sh` in a container of the
pinned python image as the lane uid, the one step that reaches an index; a complete directory is reused).
The container writes into a scratch directory of the workspace; the agent's own account then copies the
finished tree under `WHEELHOUSE_DIR` and drops the group and other write bits, so the directory the
wheelhouses live under is never made writable. Prepare then copies it into
`.wheelhouse-stash/` for a Jenkins stash. The wheels are built for the machine that ran the build,
so there is one wheelhouse and one stash per architecture: the stash is named `wheelhouse-<arch>`
(`ci/jenkins-wheelhouse.sh stash-name`) and holds only that architecture's directory
(`stash-includes`). Prepare builds on its own node, then `prepareOtherWheelhouses` visits one node of
each other label in `stageLabels()` (the shard label parameters, `FALLBACK_AGENT_LABEL` when set, the image node, the lanes' labels,
the full matrix's lanes and `ARM64_AGENT_LABEL` only when the full matrix runs) and builds and stashes there when that node's architecture has
none yet. Each architecture is therefore built once, natively, and a label has to name agents of one
architecture. Each of those visits is bounded (`OTHER_WHEELHOUSE_MINUTES`, 30): a label whose node is
never scheduled, or whose wheelhouse does not arrive in time, fails Prepare with an error naming the
label, instead of holding Prepare's own node with no wheelhouse delivered. Nothing else builds one: a shard stage, a lane, the
controller or the Arm64 stage's worker then reaches its wheelhouse one of two ways:
`ci/jenkins-wheelhouse.sh locate` finds it at the cached path on an agent that has built or
unstashed it, otherwise the stage unstashes the stash of its own architecture and asks again. A cold
agent of any prepared architecture gets its own wheels, never another's, and a node of an
unprepared architecture fails saying so. It is mounted read-only into the lane's
container and `ci/jenkins-venv.sh` makes `.venv` from it: `ci/wheelhouse.py install` runs
`pip install --no-index --find-links <wheelhouse>` and then installs the project itself
editable with `--no-deps --no-build-isolation`. With no wheelhouse the install fails, it never falls
back to an index. The controller installs `coverage` from it the same way.

The component tests (`tests/component/docs/test_wheelhouse.py`) prove the hash is stable and moves
with the lock, run the real delivery script as agents of both architectures (Prepare on each, then a
cold agent of each locating its own wheelhouse after its own stash is unstashed), run the real
`ci/jenkins-arm64-worker.sh` and `ci/jenkins-images.sh` on a cold arm64 agent with a fake docker
whose wheelhouse build fails (the worker must run from the delivered wheelhouse, and fail before any
docker call when it has none or the wrong one), and build a
wheelhouse and install from it with the index set to an address that
cannot answer. They also assert the mode rule after `build` and after `locate` of a cached and of an
unstashed owner-only tree (each assertion goes red against a scratch copy without its chmod step),
that nothing above the tree changes mode, and the one-line message for an unreadable marker. The guard fails a tier arm or shard that runs pip or makes a venv of its own, a venv
script that does not install from `$WHEELHOUSE`, and a `pip install` of the wheelhouse module without
`--no-index`, and one that stashes or unstashes a wheelhouse without the architecture in its name
or leaves out a stage label (`ARM64_AGENT_LABEL` and `FALLBACK_AGENT_LABEL` among them), and a visit to
another label's node that is unbounded, bounded above 30 minutes, or fails without naming the label. It also fails a stage of the
Jenkinsfile outside Prepare, or a `ci/*.sh` script, that builds a wheelhouse, and an Arm64 stage
that runs the worker without the looked-up `WHEELHOUSE`.

### The dependency cache

A site may run a package cache near its agents (a PyPI index and an npm registry). The repository names none: the
site gives its addresses as `RALPHD_CI_PIP_INDEX_URL`, `RALPHD_CI_NPM_REGISTRY` and `RALPHD_CI_DEPS_HEALTH_URL` in
the Jenkins environment, and a build parameter of the same meaning (`DEPS_PIP_INDEX_URL`, `DEPS_NPM_REGISTRY`,
`DEPS_HEALTH_URL`) wins over the site value, as for every other setting here (`params.X ?: env.RALPHD_CI_X` in the
Jenkinsfile and in `ci/images.Jenkinsfile`).

**One health check per build.** Prepare takes one decision, `ci/jenkins-deps-cache.sh` running `ci/deps_cache.py
decide` in a container of the pinned python image on the host network, before the wheelhouse is built:

- neither an index nor a registry is configured: no request is made and the public indexes are used;
- a cache is configured and no health URL is: the cache is used, unchecked;
- both are configured: one GET of the health URL, bounded to 10 seconds in total (connecting, the status line and
  every header: a server that trickles its answer is cut off at the bound, not each time it pauses), a redirect
  never followed (a 3xx is the answer, and it is not a 2xx). A 2xx uses the cache for the whole build. Any other
  status, a refused connection, an answer not complete within the bound, or a check that could not run logs one
  fallback line (`dependency cache: health check failed (...);
  this build uses the public package indexes`) and the whole build uses the public indexes. A retried Prepare keeps
  the first decision, so the build asks once.

The images job (`ci/images.Jenkinsfile`) is a build of its own. When Prepare runs it on a registry miss, Prepare
hands over its decision as the `DEPS_PIP_INDEX_URL` and `DEPS_NPM_REGISTRY` parameters with `DEPS_DECIDED` set, and
the images job uses them as they are: no health request, no site value, and an empty index is the public one, so a
build that fell back stays on the public indexes in the job it triggers. Run on its own (no `DEPS_DECIDED`), the
images job takes its own decision once, on its first node, the same way.

The decision is two environment values for every later step, `CI_DEPS_PIP_INDEX_URL` and `CI_DEPS_NPM_REGISTRY`
(empty: the public index). No step after Prepare asks the cache's health again: each takes these two values as
they are. They are passed explicitly to every install path:

- the wheelhouse: `ci/jenkins-wheelhouse.sh build` gives `ci/wheelhouse.py build` `--index-url` (and runs that
  container on the host network when it is set);
- the images: `ci/jenkins-images.sh` hands both to ImageSet, which adds `--build-arg NPM_REGISTRY=...` (and
  `--build-arg PIP_INDEX_URL=...`) to each build whose Dockerfile declares that ARG, in `ci/images.Jenkinsfile` as
  well as in Prepare's image step. A pushed build that carries one is pushed with `--provenance=false`, because a
  provenance attestation records the build arguments;
- `container/Dockerfile` (the job image, and the job base ImageSet derives from it) and `ci/browser/Dockerfile`
  run their npm installs in a stage of their own, `npm-packages`, which takes `ARG NPM_REGISTRY` defaulting to
  `https://registry.npmjs.org`; `container/Dockerfile` runs its pip install (ralphd, the agent SDK and its pins) in
  a stage of its own too, `pip-packages`, which takes `ARG PIP_INDEX_URL` defaulting to `https://pypi.org/simple`
  and installs under a prefix. So a build with no argument, a local `docker build` and the published product image
  use the public indexes. The image copies the installed packages out of those stages (`COPY --from=npm-packages`
  into node's global prefix, `/usr`, and `COPY --from=pip-packages` into `/usr/local`). A build argument is
  recorded with its value in the history of every `RUN` of the stage that declares it, and an image's history is
  its final stage's lineage: only `npm-packages` declares the registry and only `pip-packages` the index, so a
  cache URL never reaches the image's config (its history, `ENV` or `LABEL`), and the npm lockfile that records
  where each package came from is left behind with its stage. The job base keeps the recipe's `pip-packages` stage
  with its ARGs, the dependency list in place of the checkout, and a final stage that copies the prefix in, so it
  installs from the chosen index and its config names none either. `ci/browser/Dockerfile` installs nothing from
  pip's index;
- the images job's base recipes (`src/ralphd/testing/l2/images/*.base.Dockerfile`: `base-controller`,
  `base-worker`, `base-cli` and the six install-variant bases, `base-worker-pipuser` among them) run every pip
  install and download in a stage of their own, `pip-packages`, which takes `ARG PIP_INDEX_URL` defaulting to
  `https://pypi.org/simple` and passes it to each pip call as `--index-url`. The base copies what that stage
  installed (a prefix into `/usr/local`, a venv, a user base into `~/.local`, the downloaded wheels of an offline
  install) and declares no index itself, so ImageSet's `--build-arg PIP_INDEX_URL=...` (the published half and a
  node's own build alike) reaches the installs and never the base's config. The thin tops install only the wheel,
  offline;
- the Arm64 image stage: `ci/jenkins-arm64-image.sh` adds `--build-arg PIP_INDEX_URL=...` and
  `--build-arg NPM_REGISTRY=...` to its build of `container/Dockerfile`, each only when set, so on the fallback the
  Dockerfile's public ARG defaults stay in effect (the build's result is discarded, never published);
- the docker tier: `ci/jenkins-lane.sh` passes `CI_DEPS_PIP_INDEX_URL` into a lane as `RALPHD_TEST_PIP_INDEX_URL`,
  which only the job tail's build reads (`tests/docker_image_share.py`, the tail of `container/Dockerfile` on the
  job base): it becomes that build's `--build-arg PIP_INDEX_URL=...`, left out when empty, so the tail's
  `pip-packages` default, the public index, stays in effect on the fallback.

Neither setting is a hash input: the wheelhouse's lock hash (`ci/wheelhouse.py key`) and an image's tag
(`tree_hash`, the Dockerfile and the context) are the same with or without a cache, so a cache never splits a tag or
a wheelhouse. `tests/component/docs/test_ci_deps_cache.py` pins the decision (healthy, down, not configured,
parameter over site value, a redirect not followed, a trickled answer cut off at the bound), the images job taking
Prepare's decision, the ARG defaults, the final stage's lineage declaring no index argument and no `ENV`/`LABEL`
naming one, the pip index reaching the job image, the job base and its tail, every base recipe and every base
build (published and local, a cache chosen and the fallback, with the same tags), and the hash inputs;
`tests/component/docs/test_host_scripts_on_a_bare_agent.py` runs the Arm64 image, lane and image step scripts
against a fake docker for a chosen cache and the fallback, and `tests/component/engine/test_docker_image_share.py`
the job tail's build. The Prepare
fallback is shown by a build of the gate with an unreachable `DEPS_HEALTH_URL` while a cache is configured: its
console carries the fallback line and the build is green on the public indexes.

## The shard plan

The shard plan cuts the `unit`, `component` and `e2e and gate` selections into shards of whole
modules, or of test nodes for a module longer than the target, from recorded durations. The Gate stage runs one shard stage per plan shard (above), reading
the plan through `ci/jenkins-plan.sh`, which takes its target and count values from the `SHARD_TARGET_SECONDS`
and `SHARD_COUNT` parameters. The cut is the checked-in
[`ci/shard-plan.json`](../ci/shard-plan.json), written by
[`ci/shard_plan.py`](../ci/shard_plan.py) (stdlib only). The plan holds, per selection, the
`pytest -m` expression, the label parameter its shards' `node()` takes
(`AGENT_LABEL`, and `DOCKER_AGENT_LABEL` for `e2e-gate`, whose shards carry
`needs_docker_label: true`), the recorded seconds of each module (what a re-cut at another target or
count starts from), and the shards: an id, the recorded seconds and the module paths. A module
recorded above the target is cut by node, in target mode only: each of its shards lists the node ids
it runs in `nodes` (a parameterised id as pytest takes it), and the selection's `node_seconds` holds the
recorded seconds of every node of such a module and of every module above half the target, so a re-cut at
a smaller target can split a module the plan holds whole. A split module's nodes share shards only with
modules of the same resource class, and a module that is not split keeps its class. The module's
aggregate stays in `module_seconds`. An explicit count cuts whole modules, as the extended plan does. The e2e gate's `inseparable` list names any gate module the L2 harness
cannot run apart from another, with the reason; it is empty because each gate module runs in
its own pytest session on its own stack (`e2e_gate_inseparable` in the plan says why).

**How many shards.** The count is derived, never fixed: modules are placed longest first into
shards of at most a target duration of recorded test time (default 240 s); a module longer than the
target is packed by node, its nodes in as few shards as their time needs, and only a single node
longer than the target is a shard of its own (and fails the guard). Two values change that, as a flag of the script or as
an environment value (the Jenkins parameter of the same name reaches the script as one):

| value | flag | effect |
|---|---|---|
| `SHARD_TARGET_SECONDS` | `--target-seconds` | recorded seconds per shard; a smaller target gives more shards |
| `SHARD_COUNT` | `--shards` | an explicit count for each selection, clipped to its number of modules (an inseparable group counts as one); no shard is left empty, even when modules recorded 0 s; beats the target |

A flag beats the environment, and a count beats a target. When a build sets either value to a cut the
plan was not written with, `ci/shard_plan.py --emit` and `--shard <id>` cut the same modules again over the
recorded seconds the plan holds (and its node seconds, for a target), so a smaller target gives more,
shorter shard stages with no change to the tree. A module above the new target whose node seconds the plan
does not hold stays whole. The plan a build resolves to is checked as the plan's own cut is: `--emit` and
`--shard` run the checks that need no collection on it (a node or module placed twice, a class, and in
target mode a node recorded above the target, named, and any other shard above it) and exit 1 listing the
problems instead of printing a stage list, and `--check` runs the whole guard on it. A target the plan cannot
meet is therefore refused, not run: regenerate the plan at that target. Recorded time is the sum of a node's
junit `time`, as the build measured it (under `-n 4`, so it runs ahead of wall time). A node
the durations never saw counts 0.1 s.

**Regenerating.** Durations come from a Jenkins build's archived junit XML. Regenerate after a
test module is added, moved or removed, because the guard fails on a collected node in no shard:

    ci/shard_plan.py --build-url "$JENKINS_URL/job/ralphd/job/ci/job/<branch>/<build>"
    ci/shard_plan.py --junit <dir-or-file.xml> ...      # the same, from junit already on disk
    SHARD_TARGET_SECONDS=120 ci/shard_plan.py --junit <dir>
    ci/shard_plan.py --check                            # the guard alone, against a real collection
    ci/shard_plan.py --emit                             # the stage list a build runs (one line per shard)
    ci/shard_plan.py --shard component-07               # what one shard runs: marker, docker flag, modules

`--build-url` reads `$JENKINS_USER` and `$JENKINS_TOKEN` when they are set (a build archives its merged
`junit/junit-merged.xml`). Writing the plan runs one `pytest --collect-only` session, so it needs the dev venv;
`--emit` and `--shard` need only the standard library.

**Shard classes.** Every shard and lane of both plan files has a `class`, the kind of worker it asks
for. A selection carries its base class and each shard carries its own:

| class | what it is |
|---|---|
| `light` | the unit and component shards, the Lint and Browser gate lanes, and the extended browser shards |
| `docker` | the e2e-gate shards and every extended shard that drives a docker host |
| `heavy` | a shard whose recorded peak memory or CPU is above the light budget, whatever its selection |
| `mutation` | every shard of the mutation job (see "The mutation job"); it never appears in these plan files |

The light budget is `LIGHT_BUDGET` in `ci/shard_plan.py`, recorded in each plan as `light_budget`:
a peak memory in megabytes (`memory_mb`) and a count of busy CPUs (`cpus`). A peak above either is
heavy; a peak equal to the budget is light. Peaks are kept and compared exactly as recorded, never
rounded, so a peak a fraction above the budget is heavy. The recorded source is the plan's `module_peaks` (per
selection in `ci/shard-plan.json`, once at the top of `ci/extended-plan.json`): module to
`{"memory_mb": N, "cpus": N}`, either figure optional. A shard records the largest figure of its modules
as `peak_memory_mb` and `peak_cpus`, and a re-cut keeps them, so a shard's class follows its modules.
The plans hold no peaks until a measurement is merged in with
`ci/shard_plan.py --peaks <file>` or `ci/extended_plan.py --peaks <file>` (a JSON file of the same
shape, merged over what the plan holds, written with the plan); a plan with no peaks has no `heavy`
shard. Each planner's `--check` fails on a shard with no class or an unknown one, on a `heavy` shard whose
recorded peaks are within the budget, on a shard over the budget that is not `heavy`, on peaks that
are not the largest of the shard's modules, and on a selection, lane or budget whose recorded value is not
the planner's own.

**The guard.** `tests/component/docs/test_shard_plan.py` compares the plan with the node set of
that collection for the three selections. It fails on a collected node whose module is in no
shard, on a module in two shards, and on a planned module that collects nothing any more. For a
module cut by node it fails on a collected node in no shard or in two, on a planned node that is no
longer collected (the node set changed: regenerate), on a shard that mixes a split module's nodes with a
module of another resource class, and, in target mode, on a node recorded above the target (named) and on
any other shard above it. The same module proves the cut over a checked-in fixture of junit durations: a
smaller target gives more shards, an explicit count overrides the target, a module longer than the target
is split by node with each node in one shard, and no shard exceeds the target.

## Reports

Everything is on the Jenkins build page, built in `post { always }` so a red
build has them too (`ci/jenkins-report.sh`):

**The report step runs in containers and needs only docker on the agent.** Nothing in
`ci/jenkins-report.sh` calls the agent's own python3, java or bash, so a broken or missing
interpreter on the agent that happens to take the controller step cannot fail it or turn the build
UNSTABLE. The scripts the post block runs on the agent (`ci/jenkins-reap.sh`,
`ci/jenkins-coverage.sh`, `ci/jenkins-report.sh` and its wrapper `ci/jenkins-step.sh`) are POSIX
`#!/bin/sh` scripts. Of the agent they use docker, git, a POSIX sh and these file tools: `cp`, `mv`,
`mkdir`, `rm`, `chmod`, `ls`, `sed`, `awk`, `grep`, `cat`, `dirname` and `id` (reap hands files
back to the agent's own account). Each report tool, and the coverage combine, runs through
`ci/jenkins-step.sh <sub-step> <image> [docker options] -- <command>`: a throwaway container as the
lane uid and gid 1000:1000 (`--user`, the same identity every lane container uses), with umask 0 so
the agent's own account can archive and delete what it wrote. The workspace is mounted at its own
path, the wheelhouse read-only when `WHEELHOUSE` is set, and `HOME=/tmp`. The report makes only its
output directories (`junit/`, `allure-results/`, the report's staging directory and the tool cache)
writable for that uid. The merge, the summary and the counts (`scripts/allure_summary.py --counts`)
run in `$PY_IMAGE`, the pinned python image. Allure's Java runs in a digest-pinned multi-arch JRE
image (amd64 and arm64; override with `ALLURE_IMAGE`), so no JRE is chosen by architecture. The
Allure CLI archive is downloaded into `ALLURE_TOOL_CACHE` (a host directory; default
`.allure-tool-cache` in the workspace) and checked against the checksum `scripts/allure_report.sh`
pins. A sub-step that fails prints one console line naming it and its exit code
(`ci/jenkins-step.sh: sub-step merge-junit failed with exit code 7`; 125 to 127 are docker's own),
the other sub-steps still run so the page carries what could be built, and the script then exits 1.
`tests/component/docs/test_report_step_containers.py` runs the script over fixture results under an
agent PATH that holds only those tools, a docker stub, an `id` that answers an account other than
the lane's, and a trap for `python3`, `python`, `java` and `bash`. It asserts the trap is never hit,
every container names the pinned image with `--user 1000:1000`, a failing sub-step is named, and
reap and coverage finish under the same PATH, the coverage container as `--user 1000:1000` with the
wheelhouse mounted read-only.

- **Test Result**: the shards' and lanes' JUnit files, merged into one by `ci/merge_junit.py`.
  A node that one file records as skipped and another as passed is listed once, as passed (a node
  that needs a client only one lane's image carries, like the codex CLI behind the Responses
  proof, skips elsewhere by design); a skip with no passing copy, or beside a failure, stays.
  It never marks a build unstable on its own: the stages decide.
- **Shards line and coverage**: the controller prints `N/M shards passed` (M the plan's shards, N the
  ones whose tests passed), and `ci/jenkins-coverage.sh` combines the per-shard coverage data files
  into one report (`coverage/report.txt`, `coverage/coverage.xml`, archived). The gate measures
  branch coverage, so the report carries line and branch figures, and `ci/coverage_areas.py` splits
  the combined data file over the areas of `tests/data/layers/area-table.json` (the longest
  matching prefix wins, so `src/ralphd/engine/petitions.py` counts under `judges` only) into
  `coverage/areas.json`, archived beside the report: per area the files, the statements and
  branches counted and run, and the line and branch percentages in one decimal (an area with no
  branch counts 100.0). The combine runs
  through `ci/jenkins-step.sh` in `$PY_IMAGE` as the lane uid, installing `coverage` offline from the
  read-only wheelhouse; the script makes `coverage/` writable for that uid first. An `EXTENDED`
  build's step also runs the computed risky check ([below](#the-risky-path-rule)).
- **Coverage floor**: `ci/coverage-floor.json` holds a line and a branch floor per area, one
  decimal each (`{"areas": {"judges": {"lines": 94.1, "branches": 89.3}, ...}}`), and the same
  step ends with `ci/coverage_floor.py check`, so a floor that is not met fails the controller's
  coverage step and turns the build unstable. `check` holds every measured percentage in
  `coverage/areas.json` to its floor with **0.1 pp of rounding allowance**: a measurement up to
  0.1 pp below passes (0.05 pp below passes, 0.2 pp below fails, naming the area and the kind).
  The floor only rises. The step fetches main afresh and takes `ci/coverage-floor.json` of
  `origin/main` as the base (`coverage/base-floor.json`); a floor file that lowers or drops a
  number against it fails, naming the area. With no `origin/main`, or none that carries a
  floor file, nothing is compared and the log says so. The measurement is skipped, with the
  reason in the log, only when the build ran with an `ONLY_STAGES` that names a stage (it
  measured only some shards); the comparison with the base still runs, so a limited build cannot
  lower a floor. The step reads `ONLY_STAGES` as the Jenkinsfile does (split on commas and
  whitespace, empty pieces dropped; `ci/coverage_floor.py stages` prints the names), so a value of
  separators only, such as `" , , "`, names no stage and is a full build. A full build
  (no `ONLY_STAGES`, a blank one, or one of separators only) that has no shard coverage data is not a pass: the step
  fails with `FAIL no measurement: the coverage step produced no data`, as it does for a floor
  not met, because a floor nothing measured is a floor nothing held. With no shard data the step
  fetches main all the same and runs only the check, in the same image as the lane uid. To
  raise the floor, take `coverage/areas.json` of a green gate build and run
  `ci/coverage_floor.py raise --areas <that file>`: each number moves up to the measurement
  when the measurement is higher and stays when it is lower, and an area the file lacks is
  added. `raise` never lowers a number; a floor file edited down by hand fails the next
  build's comparison with `origin/main`. Test deletions are governed by this floor together
  with the mutation score and the clause owners (docs/testing.md "The coverage floor").
- **Allure**: every lane's Allure results merged into one
  report by `scripts/allure_report.sh`. Its `history/` is archived as
  `allure-history/` and copied into the next build of the same branch, so
  trends carry over per branch. `scripts/allure_env.sh` writes the commit,
  branch, build and image into each tier's results.
- **CI summary**: the lint verdict and ruff output, the per-tier counts from
  `scripts/allure_summary.py`, every stage that passed only on its retry on
  another agent ([Retry](#placement-labels-lock-and-retry)), and every inner
  bound that ran out (below), rendered as HTML by `ci/jenkins-report.sh`:
  headline tiles (a `retried` tile among them), a tier table, a **Retried
  stages** table, and a collapsible ruff section (open when lint failed).
  Light/dark, no JavaScript.
- **Build page summary line**: pass/fail/skip/flaky counts, linking to both
  reports, and a warning line naming each retried stage, its failed node,
  the node it passed on and the first try's error.
- **README badges**: `build` (the plugin's own), and `tests` and `lint`, which
  `post { always }` declares on every build ("not run" until the build fills
  them in). Jenkins stays on the tailnet; the homelab's public nginx proxies
  `https://int21h.mooo.com/jenkins-static/ralphd/ci/<branch>/<id>.svg` to the
  badge endpoint, because the `ralphd` folder grants anonymous
  `Job/ViewStatus` (badges only). The README shows `main`'s, each linked to its
  report in the last completed build; those links open on the tailnet only.
- **Artifacts**: the CI summary, the JUnit files, `allure-history/` and the
  timeout evidence.
- **Build history**: the root, images and mutation jobs keep their builds by age
  (`buildDiscarder(logRotator(daysToKeepStr: '14'))`); a branch other than `main` of the root job also keeps at
  most 10 builds (`main` has no count limit). The root job's two `publishHTML` reports use `keepAll: false`, so
  only the last build's copy of each stays on the controller; the archived artifacts are unchanged.
- **Images job workspace**: `onNode` in `ci/images.Jenkinsfile` runs its checkout and body in a `try` whose
  `finally` runs `cleanJobWorkspace`: it hands the workspace back (`ci/jenkins-reap.sh`) and deletes that
  workspace and its `@tmp` sibling, never another job's workspace or the per-agent wheelhouse. An abort passes
  through; any other cleanup failure is logged and the build goes on.

## Bounds, timeouts and aborts

Every step that can consume real wall clock (each venv build, each tier)
runs under **`scripts/run_bounded.sh <seconds> <label> -- <command...>`**,
whose bound is set below the lane's stage timeout and clamped further to what
is left of it (`RALPHD_JOB_STARTED_AT`, `RALPHD_JOB_BOUND_MINUTES`, less a
120 s tail). If the bound wins, it records the expiry first -- a
`RALPHD_TIMEOUT_KILL:` marker line in the log and an `*.expired` evidence file
in the lane's `RALPHD_TIMEOUT_EVIDENCE_DIR` -- then sends TERM, KILL after a
grace period, and exits 1: an ordinary failure, with the reason in the log.

The inner bounds per lane (seconds) are pinned and never raised: lint 180 +
60 + 180 + 180 (the venv build, ruff, then the layout guard's source check, then its collect-only check: the venv build takes well under a minute from the wheelhouse, so its bound leaves both guard checks 180 s), a shard 300 + 1200, the browser gate 300 + 600 + 600 (the gate selection, then the Responses client proof), an extended shard 600 + 2400 (its stage timeout is the plan's `minutes`, 55).
Each lane's sum stays under its stage timeout less a 300 s reserve (a shard's and the browser gate's
stage timeout is 30 minutes, lint's 15).

Inside a tier, every test bound scales with the stage's `RALPHD_TEST_WAIT_SCALE` (1 by default, so nothing
changes on a fast agent): each test's pytest-timeout bound (its own marker, else `--timeout`), and on the
extended path every subprocess timeout, every `deadline = now + N` loop and playwright's own action and
navigation timeouts. A slow agent does the same work more slowly, so it gets proportionally longer for
it, never a retry. `tests/component/docs/test_scaled_timeouts.py` pins that no literal bypasses the scale.

So a red lane is one of three things, and the build tells which:

- a test or lint failure: the tier's own output, and the reports;
- an inner bound that ran out: `RALPHD_TIMEOUT_KILL:` in the log and the
  bound's evidence file listed under "Inner bounds that ran out" in the CI
  summary -- this one is a statement about the commit;
- an abort (a person pressing abort, or the stage timeout itself firing when
  no inner bound did): Jenkins shows the stage as aborted, with no evidence
  file. An aborted lane is not a verdict on the commit.

## The risky-path rule

The gate proves the shards, the lint lane and the browser gate. A change to some paths is not proven
by that alone: installing and packaging, the container image and privilege separation, the
distributed transport, and the CI and harness files themselves are exercised in full only by the
full matrix (`EXTENDED`: the six install variants, the full e2e and browser tiers, the arm64 image).
[`ci/risky-paths`](../ci/risky-paths) lists those paths as globs, one per line, grouped under a
comment for each of the four kinds (`*` stays inside one path segment, `**` crosses segments, a
trailing `/` names a directory, `#` starts a comment). It is a data file: a path that moves or a new
risky file is a one-line edit of that table, and `ci/**`, `scripts/**`, `Jenkinsfile` and
`src/ralphd/testing/**` keep a change of the CI or the harness inside it.

The Jenkinsfile's last stage, **Risky paths** (`ci/jenkins-risky.sh`), fetches main, then runs
[`ci/risky_paths.py`](../ci/risky_paths.py) over the diff from the merge base of `origin/main` and
`HEAD`. It prints one `risky: <path> matches <glob>` line per risky path and then
`full matrix required` or `full matrix not required`. The answer is a report: it never marks the
build red, and a stage that cannot compute it (no main to fetch) makes the build unstable. A
maintainer reads the line before merging and starts an `EXTENDED=true` build when it says required.
The same script runs on a workstation, over the working branch against `origin/main` (else `main`)
with staged, unstaged and untracked files included:

    ci/risky_paths.py                      # this branch against main
    ci/risky_paths.py --base <ref>         # against another ref
    ci/risky_paths.py --paths-file <file>  # a list of paths, one per line ("-" is stdin)

`tests/component/docs/test_risky_paths.py` holds the table's four kinds, the matching over planted
diffs that match and that do not, the script against a planted git history, and the Jenkinsfile's
last stage.

**The computed category.** The table is also checked against what the tests cover. In an `EXTENDED`
build the controller's coverage step (`ci/jenkins-coverage.sh`) combines the gate shards' coverage
data files and the extended shards' (a shard whose id has `-ext-`) into two data files and runs
[`ci/risky_computed.py`](../ci/risky_computed.py) over them. For each source file the check takes the
union of the lines either data file ran and the part of it only the extended data ran: a file whose
union-covered lines are **more than half** extended-only is *extended-mainly*, so a change to it is
vouched for by the full matrix alone, and it must match a glob of `ci/risky-paths`. A file that does
not makes the check print `risky-computed: <path>: <n> of <m> union-covered lines only in the extended
tests, not in ci/risky-paths` for each such file and exit 1, which fails the coverage step (the build
turns unstable) after the floor check has also run. The fix is a line in the table, under the kind
the file belongs to. A file the gate mostly covers, or one the table already lists, passes. The check
is skipped, with the reason in the log, for a build with no extended data (a plain gate build) or one
limited by an `ONLY_STAGES` that names a stage (one of separators only is a full build, and is checked), and exits 2 (a usage problem, not a verdict) for a data file it cannot
read. `tests/component/docs/test_risky_computed.py` holds it over planted gate and extended data
files and a planted table: an extended-mainly file absent from the table fails naming it, the same
file listed passes, a file the gate mostly covers passes, and the half boundary.

## Guards

`tests/unit/test_jenkinsfile_guard.py` (unit layer) pins this page's rules, each
against a mutated fixture: the stages and the parallel Gate, each lane's
map entry, command and timeout, each tier's commands and inner bounds
(`ci/jenkins-tier.sh`), that the bounds fit their lanes, the nightly cron,
`EXTENDED`, the reports, the badges, the images job's workspace cleanup, the 14-day and 10-build discarders and `keepAll: false`, `notifyTelegram` last in
cleanup, the README badge block, and that the images are built in Prepare through `ImageSet`
by content hash. `tests/component/docs/test_jenkinsfile_gate_guard.py` holds the gate's shape, each
check against a planted bad file (the planted cases of the union of selections are in its sibling
`test_jenkinsfile_gate_guard_union_arm64.py`): a shard stage written by hand and not generated from the plan, a
shard stage without its bound or over 30 minutes, a literal agent label in a `node()`, the global
lock (and a lock outside the L2 stages), a node block not run through `twoTries` or a retry other
than its one `retry(count: 2)` (one only on a lost agent, a third try, one around the whole gate), a
second try that may land on the failed node, leaves the node name unquoted, waits unbounded, never falls
back to the plain label or passes without failing, a pass on the retry not recorded or reported (or one
that changes the build result), a node block that keeps its workspace or whose cleanup reaches a
per-agent cache, a fallback label that is ignored or asked for on the first try or when empty, a shard pytest without `--max-worker-restart` or `--timeout`, a shard closure without checkout
and clean (or one that does not stash in `finally`), a coverage file name shared between shards, and
nine planted collected nodes that no gate or full-matrix selection picks (the union of the plan's
markers and the lanes' `-m` expressions must equal the node set of `pytest --collect-only`).
`tests/component/docs/test_merge_junit.py` holds the merge. `tests/component/engine/test_run_bounded_timeout_marker.py` holds
`scripts/run_bounded.sh` to the behaviour above.

## Changing CI

- A new tier or lane: an entry in `GATE_LANES`, an arm in `ci/jenkins-tier.sh`, the
  guards' tables, this page and `docs/testing.md`. A new test module needs no entry, but the shard plan
  must hold it (regenerate it, above).
- A lane image: edit `ci/browser/` or `ci/docker-tier/`; the next build sees
  a new hash and Prepare builds it once on the agent (`ImageSet`, above).
- A dependency: edit `pyproject.toml`; the lock hash changes and Prepare builds a new wheelhouse
  (`ci/wheelhouse.py`). A new install step in a tier arm goes through `ci/jenkins-venv.sh`, never pip.
- A badge: declare it in `post { always }` and add it to the README block; the
  public proxy needs no change.
- Jenkins itself (plugins, agents, the job, credentials, the badge proxy) is
  configured as code in the operator's homelab repository, not here.
