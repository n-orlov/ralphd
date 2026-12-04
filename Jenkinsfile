// ralphd CI on the homelab Jenkins: multibranch job ralphd/ci (see docs/ci.md).
//
// Every branch: Prepare (reap, the wheelhouse, every image through ImageSet, the shard plan) -> Gate: one parallel map
// of self-contained stages, each on its own node(<label parameter>), none relying on
// another's node or workspace:
//   unit, component and e2e-gate shards  generated from ci/shard-plan.json (the plan
//                                        ci/jenkins-plan.sh prints): one stage per
//                                        shard, whole modules, cut by a target duration
//   Lint                                 ruff, the E9/F63/F7/F821 selection
//   Browser gate                         pytest -m "e2e and browser and gate"
// Every shard and lane is a stage with a bound of 30 minutes or less. A shard that
// loses its agent runs once more (retry with the agent condition, around that one
// node block); a test failure is never retried. Shards that need a docker host take
// the per-host L2 lock. The full matrix (EXTENDED, and the nightly timer on main)
// adds E2E full (-m "e2e and not browser", the six install variants among it),
// Browser full (-m browser) and the arm64 image and worker. The last stage, Risky paths, reports whether
// the diff against main needs that matrix (ci/risky-paths). The controller (post { always })
// unstashes every shard's results, merges the JUnit XML, combines the per-shard
// coverage files and prints "N/M shards passed". Reports are Jenkins HTML reports on
// the build page ("Allure", "CI summary"), built in post { always } so a red build
// still has them.
//
// Telegram: notifyTelegram from the homelab shared library
// (github.com/n-orlov/jenkins-library), last, in post { cleanup }.
@Library('homelab') _

import groovy.transform.Field

// What the gate's shard stages run, taken from ci/shard-plan.json in Prepare.
@Field def planShards = []
// shard id -> 'passed' (set by the shard's own stage after its tests passed).
@Field def shardResults = [:]
// The stashes the controller unstashes: one per shard and lane.
@Field def stashNames = []

// Each gate shard stage's bound, in minutes.
@Field def SHARD_MINUTES = 30

// Prepare's bound, in minutes, on reaching one node of another stage label and preparing that
// node's wheelhouse there. Past it Prepare fails, naming the label, instead of holding its own
// node while it waits for a node that is never scheduled.
@Field def OTHER_WHEELHOUSE_MINUTES = 30

// The fixed gate lanes. `first` lanes queue before the shards. image: py (the pinned
// python image), browser or docker-tier (the tags ci/jenkins-images.sh printed).
@Field def GATE_LANES = [
  [name: 'Lint', id: 'lint', minutes: 15, image: 'py', opts: '--cpus=4', first: true, l2: false],
  [name: 'Browser gate', id: 'browser-gate', minutes: 30, image: 'browser', opts: '--cpus=4 --memory=16g --pids-limit=4096 --shm-size=1g', first: false, l2: false],
]
// Added by the full matrix (EXTENDED, nightly).
@Field def FULL_LANES = [
  [name: 'E2E full', id: 'e2e-full', minutes: 120, image: 'docker-tier', opts: '--cpus=4 --memory=12g --pids-limit=4096 -v /var/run/docker.sock:/var/run/docker.sock', first: false, l2: true],
  [name: 'Browser full', id: 'browser-full', minutes: 60, image: 'browser', opts: '--cpus=4 --memory=16g --pids-limit=4096 --shm-size=1g', first: false, l2: false],
]

// What AGENT_LABEL means when it is empty: today's dedicated agent.
@Field def DEFAULT_AGENT_LABEL = 'ralphd-dedicated'

// Agent labels come from parameters, defaulting to the dedicated agent. Without site
// configuration everything runs on that one agent.
def agentLabel() {
  return (params.AGENT_LABEL ?: '').trim() ?: DEFAULT_AGENT_LABEL
}

def dockerAgentLabel() {
  return (params.DOCKER_AGENT_LABEL ?: '').trim() ?: agentLabel()
}

// The scale of the tests' event-wait bound (tests/event_wait.py: 60 s times this) for the agent class
// a stage is about to run on. The class is the label the stage's node() takes on this try, and the
// scale is a function of that label alone: DOCKER_AGENT_WAIT_SCALE (when set) for the DOCKER_AGENT_LABEL
// class, else FALLBACK_AGENT_WAIT_SCALE (when set) for the FALLBACK_AGENT_LABEL class, else
// AGENT_WAIT_SCALE. Parameters naming the same label are one class, read in that order. One value per
// class, never a global; the default is 1, so a fast agent's bound is never above 60 s. A value that is
// not a positive plain number is 1 (the helper reads it the same way).
def waitScaleFor(String label) {
  def raw = (params.AGENT_WAIT_SCALE ?: '').trim()
  def docker = (params.DOCKER_AGENT_WAIT_SCALE ?: '').trim()
  def fallback = (params.FALLBACK_AGENT_WAIT_SCALE ?: '').trim()
  if (docker && label == dockerAgentLabel()) {
    raw = docker
  } else if (fallback && fallbackLabel() && label == fallbackLabel()) {
    raw = fallback
  }
  return (raw ==~ /\d+(\.\d+)?/ && !(raw ==~ /0+(\.0+)?/)) ? raw : '1'
}

// The label a plan shard's node() takes: the plan names the parameter.
def shardLabel(Map shard) {
  return shard.docker ? dockerAgentLabel() : agentLabel()
}

// What FALLBACK_AGENT_LABEL names, empty when it is not set: where a shard whose agent was lost
// runs its one more try. Empty keeps the retry on the shard's own label.
def fallbackLabel() {
  return (params.FALLBACK_AGENT_LABEL ?: '').trim()
}

// The label the attempt-th try (1 is the first) of a shard's node block asks for. The first try is
// always the shard's own label. A second try exists only after the agent was lost (the retry's
// agent() condition), and asks for the fallback label when one is set, else the shard's own label again.
def shardAttemptLabel(Map shard, int attempt) {
  if (attempt > 1 && fallbackLabel()) {
    return fallbackLabel()
  }
  return shardLabel(shard)
}

// The one label Prepare builds the images on: the docker agents, where the docker shards and the
// l2 lanes run them.
def imageAgentLabel() {
  return dockerAgentLabel()
}

def imageRegistry() {
  return (params.IMAGE_REGISTRY ?: '').trim()
}

// The label a fixed lane's node() takes. A lane that runs a Prepare-built image (browser,
// docker-tier) queues on the image agents unless IMAGE_REGISTRY is set: without a registry the
// images live only in the daemon Prepare built them in, and nothing builds them a second time.
def laneLabel(Map lane) {
  if (lane.l2) {
    return dockerAgentLabel()
  }
  if (lane.image != 'py' && !imageRegistry()) {
    return imageAgentLabel()
  }
  return agentLabel()
}

// Runs Prepare's image step exactly once per build, on one node: Prepare's own agent when the
// image label is its label, else one node of the image label, checked out and cleaned first.
// Never both.
def onImageAgent(Closure body) {
  if (imageAgentLabel() == agentLabel()) {
    body()
    return
  }
  node(imageAgentLabel()) {
    checkout scm
    sh 'ci/jenkins-reap.sh'
    sh 'git clean -ffdxq'
    body()
  }
}

// The lane images are the tags Prepare built through ImageSet (ci/jenkins-images.sh) and kept
// in the environment: no stage builds an image, and a stage reaches one only by its tag.
def imageExpr(String image) {
  return image == 'py' ? '"$PY_IMAGE"' : (image == 'browser' ? '"$BROWSER_IMAGE"' : '"$DOCKER_TIER_IMAGE"')
}

// Prepare's image step on the current node: every L2 role, install variant and lane image, once,
// through ImageSet. Sets the lane image tags the stages read.
def prepareImages() {
  wheelhousePath()
  def refs = [:]
  def lines = sh(returnStdout: true, script: 'ci/jenkins-images.sh').trim().split('\n')
  for (int i = 0; i < lines.size(); i++) {
    def at = lines[i].indexOf('=')
    if (at > 0) {
      refs[lines[i].substring(0, at).trim()] = lines[i].substring(at + 1).trim()
    }
  }
  env.BROWSER_IMAGE = refs['lane-browser']
  env.DOCKER_TIER_IMAGE = refs['lane-docker-tier']
  if (!env.BROWSER_IMAGE || !env.DOCKER_TIER_IMAGE) {
    error('ci/jenkins-images.sh printed no lane image tags: ' + refs)
  }
}

// The wheelhouse a stage installs its venv from: the cached path when it is complete on this
// node, else the stash Prepare made for this node's architecture (wheelhouse-<arch>). Never
// built here: a node whose architecture Prepare did not build for fails with that said, it
// never reaches an index.
def wheelhousePath() {
  def locate = 'ci/jenkins-wheelhouse.sh locate'
  def path = sh(returnStdout: true, script: locate + ' || true').trim()
  if (!path) {
    def arch = sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh arch').trim()
    try {
      unstash sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh stash-name').trim()
    } catch (err) {
      error('no ' + arch + ' wheelhouse was prepared for this node (' + env.NODE_NAME + '): a stage label must name agents of one architecture')
    }
    path = sh(returnStdout: true, script: locate).trim()
  }
  return path
}

// Every distinct label a configured stage of this build runs on: the shards' two label
// parameters, the fallback label when set, the image node, and the lanes' labels, plus the full matrix's lanes and its
// Arm64 stage's ARM64_AGENT_LABEL only when the full matrix runs (the Arm64 stage's own `when`).
def stageLabels() {
  def labels = [agentLabel(), dockerAgentLabel(), imageAgentLabel()]
  if (fallbackLabel()) {
    labels << fallbackLabel()
  }
  def lanes = GATE_LANES + (env.CI_NIGHTLY == 'true' ? FULL_LANES : [])
  for (int i = 0; i < lanes.size(); i++) {
    labels << laneLabel(lanes[i])
  }
  if (env.CI_NIGHTLY == 'true' && params.ARM64_AGENT_LABEL?.trim()) {
    labels << params.ARM64_AGENT_LABEL.trim()
  }
  def distinct = []
  for (int i = 0; i < labels.size(); i++) {
    if (!distinct.contains(labels[i])) {
      distinct << labels[i]
    }
  }
  return distinct
}

// The wheelhouse of each architecture the other stage labels run on, one node of each label
// (Prepare's own node did its own). A wheelhouse is built where it runs, in a container of
// PY_IMAGE for that architecture, so each architecture is prepared once, on a node of it, and
// stashed under its own name: a cold agent of any prepared architecture unstashes its own.
// Each visit is bounded (OTHER_WHEELHOUSE_MINUTES): a label whose node is never scheduled, or
// whose wheelhouse does not arrive in time, fails Prepare with an error naming that label.
def prepareOtherWheelhouses(Map prepared) {
  def labels = stageLabels()
  for (int i = 0; i < labels.size(); i++) {
    if (labels[i] == agentLabel()) {
      continue
    }
    def label = labels[i]
    def placed = false
    try {
      timeout(time: OTHER_WHEELHOUSE_MINUTES, unit: 'MINUTES') {
        node(labels[i]) {
          placed = true
          checkout scm
          def arch = sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh arch').trim()
          if (!prepared[arch]) {
            sh 'ci/jenkins-reap.sh'
            sh 'git clean -ffdxq'
            sh 'ci/jenkins-wheelhouse.sh build'
            sh 'ci/jenkins-wheelhouse.sh stage'
            stash name: sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh stash-name').trim(),
                  includes: sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh stash-includes').trim()
            prepared[arch] = true
          }
        }
      }
    } catch (err) {
      error('Prepare could not prepare the wheelhouse of the stage label named ' + label + ' (bound ' +
            OTHER_WHEELHOUSE_MINUTES + ' minutes): ' +
            (placed ? 'its node failed or ran out of time' : 'no node of that label was scheduled') + ' (' + err + ')')
    }
  }
}

// What a shard stage runs: ci/jenkins-lane.sh around ci/jenkins-tier.sh shard <id>.
def shardCommand(Map shard) {
  def opts = '--shard-sizing --pids-limit=4096'
  def image = imageExpr('py')
  if (shard.docker) {
    opts += ' -v /var/run/docker.sock:/var/run/docker.sock'
    image = imageExpr('docker-tier')
  }
  return 'ci/jenkins-lane.sh ' + shard.id + ' ' + SHARD_MINUTES + ' ' + image + ' ' + opts +
         ' -- ci/jenkins-tier.sh shard ' + shard.id
}

def laneCommand(Map lane) {
  return 'ci/jenkins-lane.sh ' + lane.id + ' ' + lane.minutes + ' ' + imageExpr(lane.image) + ' ' + lane.opts +
         ' -- ci/jenkins-tier.sh ' + lane.id
}

// The results the controller reads, left by the lane under .lanes/<id>/.
def stashLane(String id) {
  def name = 'res-' + id
  stash(name: name, allowEmpty: true,
        includes: '.lanes/' + id + '/src/junit-*.xml,.lanes/' + id + '/src/allure-results-*/**,' +
                  '.lanes/' + id + '/src/.coverage.*,.lanes/' + id + '/src/ruff-report.txt,' +
                  '.lanes/' + id + '/evidence/**')
  stashNames << name
}

// One stage of the plan: its own node, checkout, clean workspace, venv and one shard,
// its junit and its coverage file (named by the shard id) stashed in `finally`. The
// retry wraps the node block alone: a lost agent runs this shard once more on another
// node, a failed test never does. Stages are generated from the plan, never written
// by hand.
def shardBranch(Map shard) {
  return {
    catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {
      def attempt = 0
      retry(count: 2, conditions: [agent(), nonresumable()]) {
        // One label per try: the node() it asks for and the event-wait scale of that class, so a
        // retry on FALLBACK_AGENT_LABEL takes the fallback class's scale, not the first try's.
        def nodeLabel = shardAttemptLabel(shard, ++attempt)
        node(nodeLabel) {
          stage(shard.id) {
            // Per-shard names, so another shard on this host never reaps this one's containers.
            withEnv(['BUILD_TAG=' + env.BUILD_TAG + '-' + shard.id,
                     'RALPHD_RUN_ID=' + env.RALPHD_RUN_ID + '-' + shard.id,
                     'RALPHD_TEST_WAIT_SCALE=' + waitScaleFor(nodeLabel),
                     'SHARD_CPUS=' + (params.SHARD_CPUS ?: ''),
                     'SHARD_MEMORY=' + (params.SHARD_MEMORY ?: ''),
                     'SHARD_WORKERS=' + (params.SHARD_WORKERS ?: '')]) {
              def run = {
                try {
                  timeout(time: SHARD_MINUTES, unit: 'MINUTES') {
                    checkout scm
                    sh 'ci/jenkins-reap.sh'
                    sh 'git clean -ffdxq'
                    withEnv(['WHEELHOUSE=' + wheelhousePath()]) {
                      sh shardCommand(shard)
                    }
                  }
                  shardResults[shard.id] = 'passed'
                } finally {
                  stashLane(shard.id)
                }
              }
              if (shard.docker) {
                lock(resource: 'ralphd-l2-' + env.NODE_NAME) {
                  run()
                }
              } else {
                run()
              }
            }
          }
        }
      }
    }
  }
}

// A fixed lane (lint, the browser lanes, the full matrix's e2e lane): the same shape.
def laneBranch(Map lane) {
  return {
    catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {
      retry(count: 2, conditions: [agent(), nonresumable()]) {
        def nodeLabel = laneLabel(lane)
        node(nodeLabel) {
          stage(lane.name) {
            withEnv(['BUILD_TAG=' + env.BUILD_TAG + '-' + lane.id,
                     'RALPHD_RUN_ID=' + env.RALPHD_RUN_ID + '-' + lane.id,
                     'RALPHD_TEST_WAIT_SCALE=' + waitScaleFor(nodeLabel)]) {
              def run = {
                try {
                  timeout(time: lane.minutes, unit: 'MINUTES') {
                    checkout scm
                    sh 'ci/jenkins-reap.sh'
                    sh 'git clean -ffdxq'
                    if (lane.id == 'lint') {
                      env.LINT_RESULT = 'failing'
                    }
                    withEnv(['WHEELHOUSE=' + wheelhousePath()]) {
                      sh laneCommand(lane)
                    }
                    if (lane.id == 'lint') {
                      env.LINT_RESULT = 'passing'
                    }
                  }
                } finally {
                  stashLane(lane.id)
                }
              }
              if (lane.l2) {
                lock(resource: 'ralphd-l2-' + env.NODE_NAME) {
                  run()
                }
              } else {
                run()
              }
            }
          }
        }
      }
    }
  }
}

pipeline {
  agent none

  options {
    ansiColor('xterm')
    timestamps()
    buildDiscarder(logRotator(numToKeepStr: '30'))
    disableConcurrentBuilds()
    timeout(time: 420, unit: 'MINUTES')   // ceiling; shards and lanes carry their own
    // This job's next build of a branch reads allure-history/ (the pattern
    // matches the copier's absolute name).
    copyArtifactPermission('/ralphd/ci/*')
  }

  parameters {
    booleanParam(name: 'EXTENDED', defaultValue: false,
                 description: 'Full matrix: also run E2E full and Browser full, and build the arm64 image and run an arm64 worker when ARM64_AGENT_LABEL names an agent')
    string(name: 'ARM64_AGENT_LABEL', defaultValue: '',
           description: 'Agent label of an arm64 agent: the full matrix also builds container/Dockerfile there and runs a worker through registration and a stub job. Empty: no arm64 checks')
    string(name: 'AGENT_LABEL', defaultValue: 'ralphd-dedicated',
           description: 'Agent label of the stages that need no docker host of their own: the unit and component shards, lint, the controller. Empty: the default dedicated label')
    string(name: 'DOCKER_AGENT_LABEL', defaultValue: '',
           description: 'Agent label of the stages that drive a docker host: the e2e-gate shards, E2E full, and of the one node Prepare builds the images on (the browser lanes queue there too while IMAGE_REGISTRY is empty). Empty: the same as AGENT_LABEL')
    string(name: 'FALLBACK_AGENT_LABEL', defaultValue: '',
           description: 'Agent label a shard asks for on its one more try after its agent was lost (the first try is always its own label). Empty: the retry asks for the shard own label again. A test failure is never retried. Name agents that carry what the shard needs (a docker host for the e2e-gate shards)')
    string(name: 'AGENT_WAIT_SCALE', defaultValue: '1',
           description: 'Scale of the tests event-wait bound (60 s times this) on the agents AGENT_LABEL selects. 1 is a fast agent; a slower class sets a larger value. Not a positive number: 1')
    string(name: 'DOCKER_AGENT_WAIT_SCALE', defaultValue: '',
           description: 'The same scale for the agents DOCKER_AGENT_LABEL selects. Empty: AGENT_WAIT_SCALE')
    string(name: 'FALLBACK_AGENT_WAIT_SCALE', defaultValue: '',
           description: 'The same scale for the agents FALLBACK_AGENT_LABEL selects (a shard retried there takes it). A label that DOCKER_AGENT_LABEL also names keeps DOCKER_AGENT_WAIT_SCALE. Empty: AGENT_WAIT_SCALE')
    string(name: 'SHARD_TARGET_SECONDS', defaultValue: '',
           description: 'Recorded test seconds per shard (the plan script derives the shard count from it). Empty: the plan default of about four minutes')
    string(name: 'SHARD_COUNT', defaultValue: '',
           description: 'An explicit shard count per selection; beats SHARD_TARGET_SECONDS. Empty: derived from the target')
    string(name: 'SHARD_CPUS', defaultValue: '',
           description: 'CPUs (docker --cpus) of a shard container, a positive integer. Empty: 4, the dedicated agent size. A small node sets fewer')
    string(name: 'SHARD_MEMORY', defaultValue: '',
           description: 'Memory (docker --memory, such as 12g or 2800m) of a shard container. Empty: 12g. Leave about 1.4 GB per xdist worker on a small node')
    string(name: 'SHARD_WORKERS', defaultValue: '',
           description: 'pytest-xdist workers (-n) of a unit or component shard. Empty: 4. Keep it at or below SHARD_CPUS')
    string(name: 'IMAGE_REGISTRY', defaultValue: '',
           description: 'Registry the Prepare stage pushes its ImageSet images to and other agents pull them from. Empty: nothing is pushed, the images live in the daemon of the one node Prepare built them on, and the stages that run them queue on DOCKER_AGENT_LABEL')
    string(name: 'WHEELHOUSE_DIR', defaultValue: '',
           description: 'Directory the dependency wheelhouses are cached under on each agent. Empty: a .ralphd-wheelhouse directory beside the agent job workspaces')
  }

  triggers {
    cron(env.BRANCH_NAME == 'main' ? '23 2 * * *' : '')
  }

  environment {
    // The unit and component shards' and the lint lane's image, and the root helper ci/jenkins-reap.sh runs.
    PY_IMAGE = 'python:3.12.3@sha256:3966b81808d864099f802080d897cef36c01550472ab3955fdd716d1c665acd6'
  }

  stages {
    stage('Prepare') {
      agent { label agentLabel() }
      steps {
        script {
          def nightly = params.EXTENDED || !currentBuild.getBuildCauses('hudson.triggers.TimerTrigger$TimerTriggerCause').isEmpty()
          env.CI_NIGHTLY = nightly ? 'true' : 'false'
          // The docker tier tags its images ralphd:test-<RALPHD_RUN_ID>.
          env.RALPHD_RUN_ID = 'ci-' + env.BUILD_TAG.toLowerCase().replaceAll('[^a-z0-9_.-]', '-')
          if (nightly) {
            currentBuild.description = 'nightly'
          }
        }
        // The workspace persists between builds: hand back what the last
        // one's containers wrote, then start from the checkout alone.
        sh 'ci/jenkins-reap.sh'
        sh 'git clean -ffdxq'
        script {
          // The wheelhouse, once per dependency-lock hash and architecture (ci/wheelhouse.py), cached
          // at WHEELHOUSE_DIR and stashed (one stash per architecture) for stages on agents without that path.
          env.WHEELHOUSE_LOCK = sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh lock').trim()
          sh 'ci/jenkins-wheelhouse.sh build'
          sh 'ci/jenkins-wheelhouse.sh stage'
          stash name: sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh stash-name').trim(),
                includes: sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh stash-includes').trim()
          // The same, on one node of each other stage label, so an agent of another architecture
          // has a wheelhouse built for it.
          def prepared = [:]
          prepared[sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh arch').trim()] = true
          prepareOtherWheelhouses(prepared)
          // Every image, once per build, through ImageSet (ci/jenkins-images.sh), on one node of the
          // image label. The stages that run them queue there, or pull them from IMAGE_REGISTRY.
          onImageAgent {
            prepareImages()
          }
          // The gate's shards, from the checked-in plan (cut again when SHARD_TARGET_SECONDS or SHARD_COUNT is set).
          def lines = sh(returnStdout: true, script: 'ci/jenkins-plan.sh "$PY_IMAGE"').trim().split('\n')
          for (int i = 0; i < lines.size(); i++) {
            def f = lines[i].trim().split('\t')
            if (f.size() < 5 || !(f[0] ==~ /[a-z0-9][a-z0-9-]*/)) {
              error('the shard plan printed a line that is not a shard: ' + lines[i])
            }
            planShards << [id: f[0], selection: f[1], labelParameter: f[2], docker: f[3] == 'true', seconds: f[4]]
          }
          echo planShards.size() + ' shards in the plan'
        }
      }
    }

    stage('Gate') {
      steps {
        script {
          def branches = [:]
          for (int i = 0; i < GATE_LANES.size(); i++) {
            if (GATE_LANES[i].first) {
              branches[GATE_LANES[i].name] = laneBranch(GATE_LANES[i])
            }
          }
          for (int i = 0; i < planShards.size(); i++) {
            branches[planShards[i].id] = shardBranch(planShards[i])
          }
          for (int i = 0; i < GATE_LANES.size(); i++) {
            if (!GATE_LANES[i].first) {
              branches[GATE_LANES[i].name] = laneBranch(GATE_LANES[i])
            }
          }
          if (env.CI_NIGHTLY == 'true') {
            for (int i = 0; i < FULL_LANES.size(); i++) {
              branches[FULL_LANES[i].name] = laneBranch(FULL_LANES[i])
            }
          }
          parallel branches
        }
      }
    }

    // The full matrix's arm64 build of container/Dockerfile and arm64 worker (a worker that
    // registers and finishes a stub job), ci/jenkins-arm64-image.sh and ci/jenkins-arm64-worker.sh:
    // only when a parameter names an arm64 agent. With it empty the stage does not run. The worker
    // takes the arm64 wheelhouse Prepare made for that label (wheelhousePath()), never builds one.
    // Each step's bound sits inside its own catchError: an image build that fails or runs out of
    // time fails the stage and the build, and the worker still runs and is reported.
    stage('Arm64 image') {
      when {
        beforeAgent true
        allOf {
          environment name: 'CI_NIGHTLY', value: 'true'
          expression { params.ARM64_AGENT_LABEL?.trim() }
        }
      }
      agent { label "${params.ARM64_AGENT_LABEL}" }
      steps {
        sh 'ci/jenkins-reap.sh'
        sh 'git clean -ffdxq'
        catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {
          timeout(time: 30, unit: 'MINUTES') {
            sh 'ci/jenkins-arm64-image.sh'
          }
        }
        catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {
          timeout(time: 60, unit: 'MINUTES') {
            script {
              withEnv(['WHEELHOUSE=' + wheelhousePath()]) {
                sh 'ci/jenkins-arm64-worker.sh'
              }
            }
          }
        }
      }
    }

    // The gate's last stage: does this branch's diff against main touch a path of ci/risky-paths?
    // It reports `full matrix required` or `full matrix not required` (ci/risky_paths.py) and never
    // fails the build for the answer; a stage that cannot compute it makes the build unstable.
    stage('Risky paths') {
      agent { label agentLabel() }
      steps {
        timeout(time: 10, unit: 'MINUTES') {
          catchError(buildResult: 'UNSTABLE', stageResult: 'UNSTABLE') {
            sh 'ci/jenkins-risky.sh "$PY_IMAGE"'
          }
        }
      }
    }
  }

  post {
    always {
      // The controller: a node of its own (no stage relies on another's workspace). It checks
      // out, unstashes every shard's and lane's results, and builds the reports from them.
      script {
        node(agentLabel()) {
          checkout scm
          catchError(buildResult: 'UNSTABLE', stageResult: 'FAILURE') {
            sh 'ci/jenkins-reap.sh'
          }
          sh 'git clean -ffdxq'
          for (int i = 0; i < stashNames.size(); i++) {
            try {
              unstash stashNames[i]
            } catch (err) {
              echo 'no results to unstash from ' + stashNames[i]
            }
          }
          def passed = 0
          for (int i = 0; i < planShards.size(); i++) {
            if (shardResults[planShards[i].id] == 'passed') {
              passed++
            }
          }
          echo passed + '/' + planShards.size() + ' shards passed'
          catchError(buildResult: 'UNSTABLE', stageResult: 'FAILURE') {
            withEnv(['WHEELHOUSE=' + wheelhousePath()]) {
              sh 'ci/jenkins-coverage.sh "$PY_IMAGE"'
            }
          }
          copyArtifacts projectName: env.JOB_NAME, selector: lastCompleted(), filter: 'allure-history/**',
                        target: 'previous', optional: true, fingerprintArtifacts: false
          catchError(buildResult: 'UNSTABLE', stageResult: 'FAILURE') {
            sh 'ci/jenkins-report.sh previous/allure-history'
          }
          junit testResults: 'junit/*.xml', allowEmptyResults: true,
                skipMarkingBuildUnstable: true, skipPublishingChecks: true
          publishHTML([reportName: 'Allure', reportDir: 'allure-report', reportFiles: 'index.html',
                       keepAll: true, alwaysLinkToLastBuild: true, allowMissing: true])
          publishHTML([reportName: 'CI summary', reportDir: 'ci-summary', reportFiles: 'index.html',
                       keepAll: true, alwaysLinkToLastBuild: true, allowMissing: true])
          script {
            // README badges (public via https://int21h.mooo.com/jenkins-static/
            // ralphd/ci/<branch>/<id>.svg; "build" is the plugin's own). Declared
            // on every build, so a build without counts shows "not run", not the
            // previous build's numbers.
            def testsBadge = addEmbeddableBadgeConfiguration(id: 'tests', subject: 'tests', status: 'not run', color: 'lightgrey')
            def lintBadge = addEmbeddableBadgeConfiguration(id: 'lint', subject: 'lint', status: 'not run', color: 'lightgrey')
            if (env.LINT_RESULT) {
              lintBadge.setStatus(env.LINT_RESULT)
              lintBadge.setColor(env.LINT_RESULT == 'passing' ? 'brightgreen' : 'red')
            }
            if (fileExists('ci-summary/counts.txt')) {
              def c = [:]
              readFile('ci-summary/counts.txt').split('\n').each { line ->
                def i = line.indexOf('=')
                if (i > 0) {
                  c[line.substring(0, i)] = line.substring(i + 1).trim()
                }
              }
              if (c.pass) {
                def text = 'Tests: ' + c.pass + ' passed, ' + c.fail + ' failed, ' + c.skip + ' skipped, ' + c.flaky + ' flaky'
                def ok = c.fail == '0'
                testsBadge.setStatus(ok ? c.pass + ' passed' : c.fail + ' failed')
                testsBadge.setColor(ok ? 'brightgreen' : 'red')
                addSummary(icon: ok ? 'symbol-checkmark-circle-outline plugin-ionicons-api'
                                    : 'symbol-close-circle-outline plugin-ionicons-api',
                           text: text + ' (<a href="' + env.BUILD_URL + 'Allure/">Allure</a>, ' +
                                 '<a href="' + env.BUILD_URL + 'CI_20summary/">CI summary</a>)')
              }
            }
          }
          archiveArtifacts artifacts: 'ci-summary/**, allure-history/**, junit/**, coverage/report.txt, coverage/coverage.xml, .lanes/*/evidence/**',
                           allowEmptyArchive: true
        }
      }
    }
    // Every build posts one Telegram message, with the result, failed stage,
    // commit and test counts. Only a red or aborted main or nightly build
    // makes a sound; everything else arrives silently. It needs a node (curl).
    cleanup {
      script {
        node(agentLabel()) {
          def watched = env.BRANCH_NAME == 'main' || env.CI_NIGHTLY == 'true'
          notifyTelegram(notifyOn: 'ALL', silent: watched ? null : true,
                         extra: env.CI_NIGHTLY == 'true' ? 'nightly' : null)
        }
      }
    }
  }
}
