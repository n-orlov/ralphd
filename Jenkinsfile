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
// Every gate shard and lane is a stage with a bound of 30 minutes or less. Every node block
// (each shard and lane, each of Prepare's) runs at most twice (twoTries): a failed first try is
// classified (ci/failure_class.py), and only an infrastructure failure (a lost agent, a failed
// health check, Prepare, an image pull or the wheelhouse failing, xdist workers lost running no
// test past --max-worker-restart, no junit, the bound before any test) runs it once more on another
// agent of its label, `(<label>) && !"<failed node>"`, with a bounded wait that falls back
// to the plain label and then fails, never waits forever. A test failure is never run again.
// Every failed try is listed with its class and reason (retried.tsv); a stage that passes only on
// its retry is listed as retried in the CI summary and on the build page; the build stays green.
// Every node block removes its job workspace when it ends, pass or fail (cleanJobWorkspace),
// never the per-agent caches beside it. Shards that need a docker host take
// the per-host L2 lock. The full matrix (EXTENDED, and the nightly timer on main) adds the
// extended shards, the COMPLEMENT of the gate (the gate is a subset of full): every e2e and
// browser node the gate does not run, as whole-module shards generated from
// ci/extended-plan.json (ci/extended_plan.py) on node(EXTENDED_AGENT_LABEL), and the arm64 image
// and worker. They all start together at the head of the one parallel map, so a cheap stage
// fails within minutes and the slowest shard, not the sum of the stages, sets the wall time.
// ONLY_STAGES runs chosen stages alone. Gate declares every stage any build can run (the extended
// shards, the lanes, the plan shards), each opened before it asks for a node, in one fixed order, so
// a stage view never resets: a stage outside this build's scope (the full matrix off, ONLY_STAGES,
// a failed Prepare) still appears, with a body that says it was skipped. One build of a branch runs
// at a time (disableConcurrentBuilds); a newer one queues. The last stage, Risky paths, reports whether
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
// What the full matrix's extended shards run, taken from ci/extended-plan.json in Prepare: empty
// unless the full matrix runs in this build.
@Field def extendedShards = []
// Every extended shard of ci/extended-plan.json, whether or not this build runs them: the stages Gate
// declares (a build outside the full matrix shows them skipped).
@Field def allExtendedShards = []

// Each gate shard stage's bound, in minutes.
@Field def SHARD_MINUTES = 30

// Prepare's bound, in minutes, on reaching one node of another stage label and preparing that
// node's wheelhouse there. Past it Prepare fails, naming the label, instead of holding its own
// node while it waits for a node that is never scheduled.
@Field def OTHER_WHEELHOUSE_MINUTES = 30

// The bound of each try of Prepare's own node block (checkout, the wheelhouse, the plans) and of each
// try of one of its image steps (onImageAgent), in minutes: a cold wheelhouse or image build fits.
@Field def PREPARE_MINUTES = 60
@Field def IMAGE_MINUTES = 120

// The fixed gate lanes. `first` lanes queue before the shards. image: py (the pinned
// python image), browser or docker-tier (the tags ci/jenkins-images.sh printed).
@Field def GATE_LANES = [
  [name: 'Lint', id: 'lint', minutes: 15, image: 'py', opts: '--cpus=4', first: true, l2: false, io: 'busy'],
  [name: 'Browser gate', id: 'browser-gate', minutes: 30, image: 'browser', opts: '--cpus=4 --memory=16g --pids-limit=4096 --shm-size=1g', first: false, l2: false, io: 'latency-sensitive'],
]
// Docker Hub's anonymous pull limit is per source address, and a fleet of agents shares a few. Every
// node of this build logs in to Docker Hub with the pull-only credential DOCKER_CREDENTIALS_ID names
// (Jenkins-side, never in this repository), into a throwaway DOCKER_CONFIG beside the workspace: the
// agent's own docker config is never touched, the file is readable by the lane uid (jenkins-images.sh
// and jenkins-lane.sh mount it), and it is removed when the node's work ends. A missing credential or a
// failed login is reported and the build goes on with anonymous pulls, as before. Empty parameter: off.
def dockerAuthId() {
  return (params.DOCKER_CREDENTIALS_ID ?: '').trim()
}

def withDockerAuth(Closure body) {
  def id = dockerAuthId()
  if (!id) {
    body()
    return
  }
  def cfg = pwd(tmp: true) + '/docker-config'
  def ok = false
  try {
    withEnv(['DOCKER_AUTH_CFG=' + cfg]) {
      withCredentials([usernamePassword(credentialsId: id, usernameVariable: 'DOCKER_AUTH_USER', passwordVariable: 'DOCKER_AUTH_PASS')]) {
        ok = sh(returnStatus: true, script: 'ci/jenkins-docker-login.sh') == 0
      }
    }
  } catch (err) {
    if (err.getClass().getSimpleName() == 'FlowInterruptedException') {
      throw err  // an abort or a timeout, not a missing credential
    }
    echo 'docker hub login unavailable (' + err + '): pulls on this node are anonymous'
  }
  if (!ok) {
    echo 'docker hub login failed on ' + env.NODE_NAME + ': pulls on this node are anonymous'
    body()
    return
  }
  try {
    withEnv(['DOCKER_CONFIG=' + cfg]) {
      body()
    }
  } finally {
    withEnv(['DOCKER_AUTH_CFG=' + cfg]) {
      sh 'rm -rf "$DOCKER_AUTH_CFG" || true'
    }
  }
}

// node(), with Docker Hub login around the block (withDockerAuth), and the job workspace cleaned when the
// block ends, passed or failed (cleanJobWorkspace). What a block keeps it has stashed or archived by then.
// placed() runs first on the node, before the login: what the caller notes of the node it holds (onAgent's
// placement watch and the try's node) is noted as soon as the node is placed, so neither a login that runs
// long nor an agent lost during it leaves the try without its node.
def authNode(String label, Closure placed, Closure body) {
  node(label) {
    try {
      placed()
      withDockerAuth(body)
    } finally {
      cleanJobWorkspace()
    }
  }
}

// Removes this node's job workspace and its @tmp sibling: every node block of the build ends with it, so an
// agent keeps no build's checkout, venvs, lane directories or reports. Only the job workspace goes. The
// per-agent caches beside it (WHEELHOUSE_DIR's default .ralphd-wheelhouse, ALLURE_TOOL_CACHE's
// .ralphd-allure-tool-cache), docker's images and volumes, and any other job's workspace stay. Containers write
// into the workspace as root or the lane uid, so ci/jenkins-reap.sh hands it back first, with the container
// labels cleared: it removes no container here (a parallel stage on this host may still run its own). Never
// fails the build: a cleanup that cannot finish says so and the next build's reap and `git clean` still start
// it clean.
def cleanJobWorkspace() {
  try {
    withEnv(['BUILD_TAG=', 'RALPHD_RUN_ID=']) {
      sh '[ ! -x ci/jenkins-reap.sh ] || ci/jenkins-reap.sh || true'
    }
    deleteDir()
    dir(pwd(tmp: true)) {
      deleteDir()
    }
  } catch (err) {
    if (err.getClass().getSimpleName() == 'FlowInterruptedException') {
      throw err  // an abort or a timeout, not a cleanup failure
    }
    echo 'workspace cleanup on ' + env.NODE_NAME + ' did not finish (' + err + '); the build goes on'
  }
}

// One retry for every node block of the build, on an infrastructure failure, on another agent (twoTries).
//
// The first try asks for the block's own label. A failure of it is classified on the node, before the node's
// workspace goes (classifiedTry, ci/failure_class.py: the exit status, the junit and the log tail the try left).
// An infrastructure failure (the agent lost, a failed health check, Prepare, an image pull or the wheelhouse
// failing, xdist workers lost running no test past --max-worker-restart, no junit at all, the block's bound running out
// before any test ran) runs the block once more. A test failure (an assertion, a test that ran past --timeout
// or whose xdist worker died, a lint finding) never does: the first try's failure is the block's. An abort never retries either
// (retry() lets an abort through).
// The second try asks for `(<label>) && !"<node of the first try>"`, the node name quoted for the label
// expression, so it lands on another agent of the same label (FALLBACK_AGENT_LABEL's, for a shard, when that
// is set). It never waits forever: it waits for such a node to be placed at most RETRY_AGENT_MINUTES
// (placedWithin, which bounds the placement alone, never the body's run), and the whole try, the locks the
// block takes on its node included, at most RETRY_AGENT_MINUTES on top of the block's own bound. When no node
// was placed within RETRY_AGENT_MINUTES (the failed node was the only one of its label), it asks for the plain
// label once, with the same placement bound, and when that is not placed either it fails, naming the stage and
// both labels. A first try that never got a node at all is not retried: a label nothing can schedule does not
// change by waiting again.
//
// A node that fails its health check (ci/node-health) or whose agent is lost joins the build's exclusion list
// (excludedNodes) and stays out of every later node request of the build, not only of its own retry: each
// request of a stage's node block asks for `<label> && !"<node>"` per excluded node (nodeAsks, otherAgentLabel).
// When the exclusions leave nothing placed within RETRY_AGENT_MINUTES, the request withdraws and asks for the
// plain label once, so a build never waits on a label its own exclusions emptied. The
// controller's report node and the Risky-paths agent are not twoTries blocks and never carry the exclusions.
//
// Every failed try stays visible: failedTries records the stage, which try, the node, the class and the
// reason, and the controller writes them to retried.tsv and the CI summary, with the nodes the build excluded
// and why. A stage that passes only on its second try is a flake and is listed apart (retriedStages) on the
// build page, without failing the build.
@Field def RETRY_AGENT_MINUTES = 20
// [node:, stage:, reason:] per node the build keeps out of its later node requests.
@Field def excludedNodes = []
// [stage:, failed:, node:, error:] per stage that passed only on its second try.
@Field def retriedStages = []
// [stage:, attempt:, node:, retry:, error:, cls:, reason:] per failed try (retry: the node it passed on, else '').
@Field def failedTries = []

// A node name as a label expression atom: quoted, with `\` and `"` escaped.
def quotedLabelAtom(String name) {
  return '"' + name.replace('\\', '\\\\').replace('"', '\\"') + '"'
}

// A node request's label without the given nodes: the label (in parentheses unless it is one plain name, so
// a label expression binds as a whole), then ` && !"<node>"` for each node, quoted as quotedLabelAtom does.
def otherAgentLabel(String label, List nodes) {
  def expr = label ==~ /[A-Za-z0-9_.-]+/ ? label : '(' + label + ')'
  for (int i = 0; i < nodes.size(); i++) {
    expr += ' && !' + quotedLabelAtom(nodes[i])
  }
  return nodes ? expr : label
}

// The names of the nodes the build keeps out of its node requests (a copy, built by index).
def excludedNodeNames() {
  def names = []
  for (int i = 0; i < excludedNodes.size(); i++) {
    names << excludedNodes[i].node
  }
  return names
}

// Whether a failed try's reason (ci/failure_class.py) says its node is the fault: the agent was lost, the node
// failed ci/node-health, or the node could not even run the classifier afterwards.
def nodeFaultReason(String reason) {
  return reason.startsWith('agent-lost:') || reason.startsWith('health-check-failed:') ||
         reason.startsWith('classifier-unavailable: the node could not run it')
}

// Puts the node of a failed try on the build's exclusion list when the reason names the node. True when the
// node is on the list afterwards (once per node: the first reason stays).
def excludeNode(String node, String stage, String reason) {
  if (!node || !nodeFaultReason(reason)) {
    return false
  }
  if (!excludedNodeNames().contains(node)) {
    excludedNodes << [node: node, stage: stage, reason: reason]
    echo 'ralphd: node ' + node + ' is excluded from the rest of the build (' + stage + ': ' + reason + ')'
  }
  return true
}

// The labels a node request asks for, in turn: the label without the excluded nodes (and, for a second try,
// the node the first try failed on), then the plain label when that differs. A request without exclusions asks
// for the label alone.
def nodeAsks(String label, String failedNode) {
  def nodes = excludedNodeNames()
  if (failedNode && !nodes.contains(failedNode)) {
    nodes << failedNode
  }
  def asks = [otherAgentLabel(label, nodes)]
  if (asks[0] != label) {
    asks << label
  }
  return asks
}

// The bound of a whole first try (its wait for a node and its run), in minutes, 0 for none: a block that bounds
// its first try (boundFirst) its own minutes, any other none. A first try's request that carries exclusions is
// still placed within RETRY_AGENT_MINUTES or moves on to the plain label (onAgent, placementBound).
def firstTryBound(Map o) {
  return o.boundFirst ? o.minutes : 0
}

// How long ask `i` of a try's node request (nodeAsks) may wait to be placed, in minutes, 0 for as long as the
// queue does: RETRY_AGENT_MINUTES for every ask of a second try and for every ask with another after it (the
// label without the excluded nodes, before the plain label); a first try's last ask waits as long as the queue.
def placementBound(String failedNode, int i, List asks) {
  return failedNode || i < asks.size() - 1 ? RETRY_AGENT_MINUTES : 0
}

// An error's first line, at most 200 characters: what the flake record says of the first try.
def firstErrorLine(err) {
  def s = ('' + err).trim()
  def nl = s.indexOf('\n')
  if (nl >= 0) {
    s = s.substring(0, nl)
  }
  return s.size() > 200 ? s.substring(0, 200) + '...' : s
}

// Text for the build page's HTML summary.
def htmlText(String s) {
  return s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
}

// A per-agent cache directory beside the job workspaces (where WHEELHOUSE_DIR's default lives), which
// cleanJobWorkspace never removes.
def agentCacheDir(String name) {
  def ws = env.WORKSPACE
  def slash = ws.lastIndexOf('/')
  return (slash > 0 ? ws.substring(0, slash) : ws) + '/' + name
}

// Runs body(label) in a node, at most twice (see above). o.name: the stage the record and messages name.
// o.label: { int attempt -> label } (1 is the first try): the label the try asks for before any exclusion,
// which the body also gets, so the wait scale follows the label class, never the exclusion. o.minutes: the
// body's own bound (the body applies it). o.boundFirst: the first try's wait for a node is bounded by o.minutes
// too (Prepare's visits to other labels). o.kind: what ci/failure_class.py is told the block is (`shard`, the
// default; `lint`, a lane that writes no junit; Prepare's own blocks `prepare`, `images`, `wheelhouse`).
def twoTries(Map o, Closure body) {
  def attempt = 0
  def failedNode = ''
  def firstError = ''
  def firstFailure = null
  def firstTry = null
  def held = [node: '']
  def failure = [cls: '', reason: '', node: '']
  def tried = { String l -> classifiedTry(o, l, body, failure) }
  retry(count: 2) {
    attempt++
    def label = o.label.call(attempt)
    failure.cls = ''
    failure.reason = ''
    failure.node = ''
    if (attempt == 1) {
      try {
        onAgent(o, label, '', firstTryBound(o), held, tried)
      } catch (err) {
        failedNode = held.node
        firstError = firstErrorLine(err)
        firstFailure = err
        firstTry = recordFailedTry(o, 1, failedNode, failure, firstError)
        echo 'ralphd retry: ' + o.name + ' failed on ' + (failedNode ?: 'no node') + ' as ' + firstTry.cls + ' (' +
             firstTry.reason + '; ' + firstError + ')'
        throw err
      }
    } else {
      if (!failedNode) {
        error(o.name + ': its first try got no node of ' + label + ', so no second try (' + firstError + ')')
      }
      if (firstTry.cls != 'infrastructure') {
        echo 'ralphd retry: ' + o.name + ' is not run again: its failure on ' + failedNode + ' is a ' + firstTry.cls +
             ' failure (' + firstTry.reason + ')'
        throw firstFailure
      }
      def passedOn = ''
      try {
        passedOn = onAgent(o, label, failedNode, RETRY_AGENT_MINUTES + o.minutes, held, tried)
      } catch (err) {
        recordFailedTry(o, 2, held.node, failure, firstErrorLine(err))
        throw err
      }
      firstTry.retry = passedOn
      retriedStages << [stage: o.name, failed: failedNode, node: passedOn, error: firstError]
      echo 'ralphd retry: ' + o.name + ' passed on its second try on ' + passedOn + ' after failing on ' +
           failedNode + ' (' + firstError + ')'
    }
  }
}

// body(label) on the node this try holds. A failure is classified here, on the node, while its workspace still
// holds the try's junit and log (the node block removes it when it ends): the class and reason go to `failure`,
// the failure goes on unchanged. A bound that ran out is told to the classifier: the body's own timeout ended it
// after as long as the block's bound.
def classifiedTry(Map o, String label, Closure body, Map failure) {
  def started = System.currentTimeMillis()
  try {
    body(label)
  } catch (err) {
    failure.node = env.NODE_NAME
    def bound = err.getClass().getSimpleName() == 'FlowInterruptedException' &&
                System.currentTimeMillis() - started >= o.minutes * 60000L - 5000L
    def found = classifyFailure(o, err, bound)
    failure.cls = found.cls
    failure.reason = found.reason
    throw err
  }
}

// An exit status in a failure's text (`script returned exit code 75`): its digits, '' when there is none.
def exitStatusOf(String text) {
  def key = 'exit code '
  def at = text.indexOf(key)
  if (at < 0) {
    return ''
  }
  def digits = ''
  for (int i = at + key.length(); i < text.length(); i++) {
    def c = text.substring(i, i + 1)
    if ('0123456789'.indexOf(c) < 0) {
      break
    }
    digits += c
  }
  return digits
}

// [cls:, reason:] of the failed try that just ended on this node, from ci/failure_class.py (in a throwaway
// container of PY_IMAGE, as the other tool steps run): the step's exit status, the junit files and the log the
// lane kept (ci/jenkins-lane.sh, .tries) and Jenkins' own error text. A node that cannot run the classifier
// after a failure (the agent, its docker or its checkout gone) is itself infrastructure.
def classifyFailure(Map o, err, boolean bound) {
  try {
    def text = '' + err
    writeFile file: '.tries/error.txt', text: text
    def args = ' --kind ' + (o.kind ?: 'shard') + (bound ? ' --bound' : '')
    def status = exitStatusOf(text)
    if (status) {
      args += ' --status ' + status
    }
    def out = sh(returnStdout: true,
                 script: 'ci/jenkins-step.sh failure-class "$PY_IMAGE" -- python ci/failure_class.py' + args +
                         ' --error-file .tries/error.txt --junit ".lanes/*/src/junit-*.xml" --log ".tries/*.log"').trim()
    def line = out.substring(out.lastIndexOf('\n') + 1)
    def tab = line.indexOf('\t')
    def cls = tab > 0 ? line.substring(0, tab) : ''
    if (cls == 'infrastructure' || cls == 'test') {
      return [cls: cls, reason: line.substring(tab + 1)]
    }
    return [cls: 'infrastructure', reason: 'classifier-unavailable: it printed no class (' + firstErrorLine(out) + ')']
  } catch (classifyErr) {
    return [cls: 'infrastructure', reason: 'classifier-unavailable: the node could not run it (' + firstErrorLine(classifyErr) + ')']
  }
}

// One failed try on the record (failedTries). A try that failed outside its body (on its node, or asking for
// one) was never classified: the node or the request failed, which is infrastructure.
def recordFailedTry(Map o, int attempt, String node, Map failure, String error) {
  if (!failure.cls) {
    failure.cls = 'infrastructure'
    failure.reason = 'agent-lost: the try failed outside its body, on its node or asking for one'
  }
  def entry = [stage: o.name, attempt: attempt, node: failure.node ?: node, retry: '', error: error,
               cls: failure.cls, reason: failure.reason]
  // A node that failed its health check or lost its agent stays out of the build's later node requests.
  entry.excluded = excludeNode(entry.node, o.name, failure.reason)
  failedTries << entry
  return entry
}

// A try's node request: body(label) on a node of the first label of nodeAsks, else of the plain label. Each ask
// waits at most placementBound minutes to be placed (placedWithin: the placement alone, 0 for as long as the
// queue does), and the whole try, the run included, at most `bound` minutes (0: none). held.node names the node
// the try was placed on, as soon as it is placed: authNode's placed hook notes it before the Docker Hub login,
// so a login that runs long is never taken for a placement that ran out, and a try that loses its agent during
// the login still names its node (recordFailedTry, excludeNode). Returns that node. Only an ask that no node was placed for
// (within its placement bound, or before `bound` ran out) moves on to the next; a try that ran on a node and
// failed there, and an abort, are the block's.
def onAgent(Map o, String label, String failedNode, def bound, Map held, Closure body) {
  def asks = nodeAsks(label, failedNode)
  held.node = ''
  for (int i = 0; i < asks.size(); i++) {
    def placedOn = ''
    def place = placementBound(failedNode, i, asks)
    def placing = [node: '', late: false]
    def started = System.currentTimeMillis()
    try {
      if (failedNode || asks[i] != label) {
        echo 'ralphd retry: ' + o.name + ' asks for ' + asks[i] + (place > 0 ? ' (placed within ' + place + ' minutes)' : '') +
             (bound > 0 ? ' (bound ' + bound + ' minutes)' : '')
      }
      timeoutMinutes(bound) {
        placedWithin(place, placing) {
          authNode(asks[i], {
            placedOn = placedNode(placing)
            held.node = placedOn
          }) {
            body(label)
          }
        }
      }
      return placedOn
    } catch (err) {
      if (placing.late) {
        echo 'ralphd retry: no node of ' + asks[i] + ' was placed within ' + place + ' minutes'
      } else if (bound <= 0 || placedOn || System.currentTimeMillis() - started < bound * 60000L - 5000L) {
        throw err
      } else {
        echo 'ralphd retry: no node of ' + asks[i] + ' was placed within ' + bound + ' minutes'
      }
    }
  }
  error(o.name + ': no node of ' + asks.join(' nor ') + ' was placed in time (within ' + RETRY_AGENT_MINUTES +
        ' minutes each' + (bound > 0 ? ', the try bounded at ' + bound + ' minutes' : '') + ')')
}

// ask() -- a node request whose body begins with placedNode(placing) -- with its wait for a node bounded at
// `minutes` (0: as long as the queue does). Only the placement is bounded: a watch beside the request ends as soon as a
// node is placed, and the body then runs under its own bounds. When no node was placed in time, the watch sets
// placing.late and fails, which withdraws the request (failFast) and fails this step.
def placedWithin(def minutes, Map placing, Closure ask) {
  if (minutes <= 0) {
    ask()
    return
  }
  def deadline = System.currentTimeMillis() + minutes * 60000L
  parallel(failFast: true, request: {
    ask()
  }, placement: {
    waitUntil(initialRecurrencePeriod: 15000, quiet: true) {
      placing.node || System.currentTimeMillis() >= deadline
    }
    if (!placing.node) {
      placing.late = true
      error('no node was placed within ' + minutes + ' minutes')
    }
  })
}

// The node a request of placedWithin was placed on, noted for its watch. A node placed after the watch gave up
// (placing.late) is left at once: the request was already withdrawn.
def placedNode(Map placing) {
  if (placing.late) {
    error('a node was placed only after its placement bound ran out')
  }
  placing.node = env.NODE_NAME
  return placing.node
}

// body() under a timeout of `minutes`; without a bound (0) it runs as it is.
def timeoutMinutes(def minutes, Closure body) {
  if (minutes > 0) {
    timeout(time: minutes, unit: 'MINUTES') {
      body()
    }
  } else {
    body()
  }
}

// What AGENT_LABEL means when neither it nor the site's RALPHD_CI_AGENT_LABEL is set: the dedicated agent.
// The parameter itself defaults to empty, so the site's global applies.
@Field def DEFAULT_AGENT_LABEL = 'ralphd-dedicated'

// Agent labels come from parameters, then the site's RALPHD_CI_* globals, defaulting to the
// dedicated agent. Without site configuration everything runs on that one agent.
def agentLabel() {
  return (params.AGENT_LABEL ?: env.RALPHD_CI_AGENT_LABEL ?: '').trim() ?: DEFAULT_AGENT_LABEL
}

def dockerAgentLabel() {
  return (params.DOCKER_AGENT_LABEL ?: env.RALPHD_CI_DOCKER_AGENT_LABEL ?: '').trim() ?: agentLabel()
}

// Where the extended shards run: EXTENDED_AGENT_LABEL (a label or a label expression naming several
// workers), else the docker agents. Never a literal here: the value is supplied at dispatch.
def extendedLabel() {
  return (params.EXTENDED_AGENT_LABEL ?: env.RALPHD_CI_EXTENDED_AGENT_LABEL ?: '').trim() ?: dockerAgentLabel()
}

// The words of a comma or space separated parameter, as a List built by index. Never call a closure
// method (findAll, each, collect) on the String[] that split() returns: the pipeline's saved state
// would hold a non-serializable array iterator, and a save while it is live fails the stage with
// NotSerializableException (a parallel branch's step finishing is enough to trigger one).
def splitWords(String v) {
  def parts = v.split(/[\s,]+/) as List
  def words = []
  for (int i = 0; i < parts.size(); i++) {
    if (parts[i]) {
      words << parts[i]
    }
  }
  return words
}

// The architectures the extended label's agents span (EXTENDED_ARCHES, space or comma separated
// agent labels such as `amd64 arm64`). A label naming agents of several architectures needs each
// one's wheelhouse: Prepare visits `(<extended label>) && <arch>` for each. Empty: one architecture.
def extendedArches() {
  def v = (params.EXTENDED_ARCHES ?: env.RALPHD_CI_EXTENDED_ARCHES ?: '').trim()
  return v ? splitWords(v) : []
}

// Extra workers the gate's unit and component shards and Lint may also run on (GATE_WORKER_LABEL, else the site's
// RALPHD_CI_GATE_WORKER_LABEL): a label or expression, possibly of another architecture than AGENT_LABEL.
// Empty: the gate runs on its own labels only. Prepare, the controller, the image node and the
// extended shards placed on the gate's class never take it.
def gateWorkerLabel() {
  return (params.GATE_WORKER_LABEL ?: env.RALPHD_CI_GATE_WORKER_LABEL ?: '').trim()
}

// The architectures GATE_WORKER_LABEL spans when it names agents of several (GATE_WORKER_ARCHES, else the
// site's RALPHD_CI_GATE_WORKER_ARCHES), as EXTENDED_ARCHES is for the extended label. Empty: one.
def gateWorkerArches() {
  def v = (params.GATE_WORKER_ARCHES ?: env.RALPHD_CI_GATE_WORKER_ARCHES ?: '').trim()
  return v ? splitWords(v) : []
}

// A gate stage's label: its own label, or that or the gate workers when GATE_WORKER_LABEL is set. Only
// the unit and component shards and Lint take it.
def gateLabel(String own) {
  def workers = gateWorkerLabel()
  return workers ? '(' + own + ') || (' + workers + ')' : own
}

// ONLY_STAGES: the stage names a build is limited to, comma or space separated. Each names a shard
// id, a selection (unit, component, e2e-gate, e2e-ext, browser-ext), a lane id (lint,
// browser-gate), an arm64 stage id, or a group (gate, extended, arm64, risky). Empty: every stage
// the build would run anyway.
def onlyStages() {
  return splitWords(params.ONLY_STAGES ?: '')
}

// Whether a stage that answers to `names` (its id, its selection and its group) is selected.
def stageSelected(List names) {
  def only = onlyStages()
  if (only.isEmpty()) {
    return true
  }
  for (int i = 0; i < names.size(); i++) {
    if (only.contains(names[i])) {
      return true
    }
  }
  return false
}

// A selection that names an extended shard or selection, the extended group, or an arm64 stage
// turns the full matrix on for this build, as EXTENDED does.
def selectionNamesFullMatrix() {
  def only = onlyStages()
  for (int i = 0; i < only.size(); i++) {
    if (only[i] == 'extended' || only[i] == 'arm64' || only[i] ==~ /(e2e|browser)-ext(-\d+)?|arm64-.*/) {
      return true
    }
  }
  return false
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

// The scale for the node a stage landed on: any shard or lane on a node GATE_WORKER_LABEL matches -- a gate
// stage the workers took, or an extended one whose own label also spans those agents -- runs at the workers'
// scale, GATE_WORKER_WAIT_SCALE (env RALPHD_CI_GATE_WORKER_WAIT_SCALE), else the scale an extended shard's
// class gets; the scale belongs to the agent, not to the stage that reached it. Every other stage keeps
// waitScaleFor its label.
def stageWaitScale(String label) {
  def workers = gateWorkerLabel()
  if (workers && onGateWorker()) {
    def raw = (params.GATE_WORKER_WAIT_SCALE ?: env.RALPHD_CI_GATE_WORKER_WAIT_SCALE ?: '').trim()
    return (raw ==~ /\d+(\.\d+)?/ && !(raw ==~ /0+(\.0+)?/)) ? raw : waitScaleFor(extendedLabel())
  }
  return waitScaleFor(label)
}

// The shard classes (ci/shard_plan.py, ci/extended_plan.py: `light`, `docker`, `heavy`, and `mutation` for
// the mutation job's shards) each have a site setting naming the agents they run on: a build parameter, else
// the site's RALPHD_CI_<name> variable. An empty setting is no setting: the class keeps the label it had before
// the classes existed (AGENT_LABEL, DOCKER_AGENT_LABEL, EXTENDED_AGENT_LABEL, GATE_WORKER_LABEL).
def lightClassLabel() {
  return (params.LIGHT_LABEL ?: env.RALPHD_CI_LIGHT_LABEL ?: '').trim()
}

def dockerClassLabel() {
  return (params.DOCKER_LABEL ?: env.RALPHD_CI_DOCKER_LABEL ?: '').trim()
}

def heavyClassLabel() {
  return (params.HEAVY_LABEL ?: env.RALPHD_CI_HEAVY_LABEL ?: '').trim()
}

def mutationClassLabel() {
  return (params.MUTATION_LABEL ?: env.RALPHD_CI_MUTATION_LABEL ?: '').trim()
}

// The label a class's own setting names, empty when it is not set (the caller then keeps today's label).
// A mutation shard whose setting is empty takes the heavy class's label: its own setting, else the label
// the extended shards ask for.
def classLabel(String cls) {
  if (cls == 'light') {
    return lightClassLabel()
  }
  if (cls == 'docker') {
    return dockerClassLabel()
  }
  if (cls == 'heavy') {
    return heavyClassLabel()
  }
  if (cls == 'mutation') {
    return mutationClassLabel() ?: (heavyClassLabel() ?: extendedLabel())
  }
  return ''
}

// The label a plan shard's node() takes: the plan names the parameter, and a gate shard that needs no
// docker host of its own (unit, component) may also take the gate workers (gateLabel). A docker gate shard
// keeps DOCKER_AGENT_LABEL: its L2 scenarios ran six times slower on an arm64 worker and timed out a route
// (proof build 39). An extended shard whose plan placement is `gate` (a worker class, never a node) takes
// the gate's own label of its kind, never the gate workers.
def shardLabel(Map shard) {
  def site = classLabel(shard.shardClass)
  if (shard.ext && shard.placement != 'gate') {
    return site ?: extendedLabel()
  }
  def own = site ?: (shard.docker ? dockerAgentLabel() : agentLabel())
  return (shard.ext || shard.docker) ? own : gateLabel(own)
}

// What FALLBACK_AGENT_LABEL names, empty when it is not set: where a shard whose first try failed
// runs its one more try. Empty keeps the retry on the shard's own label.
def fallbackLabel() {
  return (params.FALLBACK_AGENT_LABEL ?: '').trim()
}

// The label the attempt-th try (1 is the first) of a shard's node block asks for, before twoTries
// excludes the node the first try failed on. The first try is always the shard's own label. The second
// asks for the fallback label when one is set, else the shard's own label again.
def shardAttemptLabel(Map shard, int attempt) {
  if (attempt > 1 && fallbackLabel()) {
    return fallbackLabel()
  }
  return shardLabel(shard)
}

// The one label Prepare builds the images on: the docker agents, where the docker shards and the
// l2 lanes run them. A site whose docker agents are not all able to build both architectures names the
// ones that are in RALPHD_CI_IMAGE_AGENT_LABEL (Jenkins environment); a DOCKER_AGENT_LABEL parameter
// given on purpose wins over it.
def imageAgentLabel() {
  def site = (env.RALPHD_CI_IMAGE_AGENT_LABEL ?: '').trim()
  if (site && !(params.DOCKER_AGENT_LABEL ?: '').trim()) {
    return site
  }
  return dockerAgentLabel()
}

// The registry the images are pushed to. A parameter wins; else the site's RALPHD_CI_IMAGE_REGISTRY, set in
// the Jenkins global environment, so a site with more than one docker daemon distributes by default.
def imageRegistry() {
  return (params.IMAGE_REGISTRY ?: env.RALPHD_CI_IMAGE_REGISTRY ?: '').trim()
}

// The site's dependency cache (docs/ci.md "The dependency cache"): a pip index, an npm registry and the URL
// that answers 2xx while the cache is up. Each is a build parameter, else the site's RALPHD_CI_* variable.
def depsPipIndexUrl() {
  return (params.DEPS_PIP_INDEX_URL ?: env.RALPHD_CI_PIP_INDEX_URL ?: '').trim()
}

def depsNpmRegistry() {
  return (params.DEPS_NPM_REGISTRY ?: env.RALPHD_CI_NPM_REGISTRY ?: '').trim()
}

def depsHealthUrl() {
  return (params.DEPS_HEALTH_URL ?: env.RALPHD_CI_DEPS_HEALTH_URL ?: '').trim()
}

// Prepare's one decision per build (ci/jenkins-deps-cache.sh, ci/deps_cache.py): the cache is used only when
// it is configured and its one bounded health request answered 2xx, or when no health URL is set. Anything
// else logs one fallback line and the whole build uses the public indexes. Sets CI_DEPS_PIP_INDEX_URL and
// CI_DEPS_NPM_REGISTRY for every later step (the wheelhouse, the images); empty means the public index.
// A retried Prepare keeps the first try's decision, so the build asks once.
def decideDepsCache() {
  if (env.CI_DEPS_DECIDED == 'true') {
    return
  }
  def chosen = [CI_DEPS_PIP_INDEX_URL: '', CI_DEPS_NPM_REGISTRY: '']
  withEnv(['DEPS_PIP_INDEX_URL=' + depsPipIndexUrl(), 'DEPS_NPM_REGISTRY=' + depsNpmRegistry(),
           'DEPS_HEALTH_URL=' + depsHealthUrl()]) {
    try {
      def lines = sh(returnStdout: true, script: 'ci/jenkins-deps-cache.sh').trim().split('\n')
      for (int i = 0; i < lines.size(); i++) {
        def at = lines[i].indexOf('=')
        if (at > 0 && chosen.containsKey(lines[i].substring(0, at).trim())) {
          chosen[lines[i].substring(0, at).trim()] = lines[i].substring(at + 1).trim()
        }
      }
    } catch (err) {
      if (err.getClass().getSimpleName() == 'FlowInterruptedException') {
        throw err  // an abort or a timeout, not a failed check
      }
      echo 'dependency cache: the health check could not run (' + err + '); this build uses the public package indexes'
    }
  }
  env.CI_DEPS_PIP_INDEX_URL = chosen.CI_DEPS_PIP_INDEX_URL
  env.CI_DEPS_NPM_REGISTRY = chosen.CI_DEPS_NPM_REGISTRY
  env.CI_DEPS_DECIDED = 'true'
}

// Whether this build schedules a stage that runs on arm64 nodes: the arm64 stages' ARM64_AGENT_LABEL, or a
// stage label that names arm64 (the full matrix's extended label, a shard label). Only then are the images
// published for arm64 too, so the gate alone never pays for an arm64 build.
def arm64Consumers() {
  def labels = stageLabels()
  for (int i = 0; i < labels.size(); i++) {
    if (labels[i] ==~ /(?s).*\b(arm64|aarch64)\b.*/) {
      return true
    }
  }
  return false
}

// The Jenkins job that builds and publishes the heavy images (ci/images.Jenkinsfile): an absolute job path, a
// site setting (RALPHD_CI_IMAGES_JOB) so a fork or another folder names its own; there is no default.
def imagesJob() {
  def job = (env.RALPHD_CI_IMAGES_JOB ?: '').trim()
  if (!job) {
    error('RALPHD_CI_IMAGES_JOB (the absolute path of the job that publishes the heavy images) is not set')
  }
  return job
}

// The label a fixed lane's node() takes. A lane that runs a Prepare-built image (browser,
// docker-tier) queues on the image agents unless IMAGE_REGISTRY is set: without a registry the
// images live only in the daemon Prepare built them in, and nothing builds them a second time. Only a py
// lane (Lint) may also take the gate workers: Browser gate took 510 s on an arm64 worker against about
// 70 s (proof build 38), so it keeps AGENT_LABEL.
def laneLabel(Map lane) {
  if (lane.l2) {
    return dockerAgentLabel()
  }
  if (lane.image != 'py' && !imageRegistry()) {
    return imageAgentLabel()
  }
  return lane.image == 'py' ? gateLabel(agentLabel()) : agentLabel()
}

// One node of the image label, checked out and cleaned, for a part of Prepare's image step. Prepare calls
// it outside any node of its own, so the build holds this one executor and no other while the body runs.
def onImageAgent(Closure body) {
  // A failed step runs once more on another node of the label (twoTries), as a shard does; the body is
  // idempotent (it asks the registry, pulls and tags again).
  twoTries(name: 'Prepare images', kind: 'images', minutes: IMAGE_MINUTES, label: { int attempt -> imageAgentLabel() }) { String nodeLabel ->
    timeout(time: IMAGE_MINUTES, unit: 'MINUTES') {
      checkout scm
      sh 'ci/jenkins-reap.sh'
      sh 'git clean -ffdxq'
      body()
    }
  }
}

// The lane images are the tags Prepare built through ImageSet (ci/jenkins-images.sh) and kept
// in the environment: no stage builds an image, and a stage reaches one only by its tag.
def imageExpr(String image) {
  return image == 'py' ? '"$PY_IMAGE"' : (image == 'browser' ? '"$BROWSER_IMAGE"' : '"$DOCKER_TIER_IMAGE"')
}

// One run of ci/jenkins-images.sh on the current node (IMAGES_MODE, see the script). This pipeline never
// pushes and never logs in to push: with a registry it only pulls (anonymously) what the images job
// published and builds the thin tops locally; without one it builds everything in this node's daemon.
// Returns what it printed.
def runImages(Map o) {
  wheelhousePath()
  def out = ''
  withEnv(['IMAGE_REGISTRY=' + imageRegistry(), 'IMAGE_PLATFORMS=' + (o.platforms ?: ''),
           'IMAGES_MODE=' + (o.mode ?: ''), 'IMAGES_PLATFORM=' + (o.platform ?: ''),
           'IMAGES_PINNED=' + (o.pinned ?: ''), 'IMAGES_HEAVY=' + (o.heavy ? '1' : '')]) {
    out = sh(returnStdout: true, script: 'ci/jenkins-images.sh')
  }
  return out
}

// Reads the `<role>=<ref>` lines the image step printed and sets the lane image tags the stages read.
def setImageRefs(String out) {
  def refs = [:]
  def lines = out.trim().split('\n')
  for (int i = 0; i < lines.size(); i++) {
    def at = lines[i].indexOf('=')
    if (at > 0) {
      refs[lines[i].substring(0, at).trim()] = lines[i].substring(at + 1).trim()
    }
  }
  env.BROWSER_IMAGE = refs['lane-browser']
  env.DOCKER_TIER_IMAGE = refs['lane-docker-tier']
  // the heavy head of the job image, which the docker tier's modules build only the thin tail on
  // (tests/docker_image_share.py); jenkins-lane.sh hands it to the lane as RALPHD_TEST_JOB_BASE
  env.RALPHD_TEST_JOB_BASE = refs['job-base'] ?: ''
  if (!env.BROWSER_IMAGE || !env.DOCKER_TIER_IMAGE) {
    error('ci/jenkins-images.sh printed no lane image tags: ' + refs)
  }
}

// Prepare's image step: what every L2 role, install variant and lane image needs, through ImageSet; sets
// the lane image tags the stages read. Normal builds never build a heavy image (an OS, the dependencies, a
// browser): on a node of the image label Prepare asks the registry which it lacks; when none is missing it
// pulls the bases and builds each top (the wheel and a copy) there in seconds. When some are missing it
// leaves that node, runs the images job (imagesJob, native on each architecture) and waits for it holding
// no executor (the job needs nodes of the same labels), then takes a node again to pull. Without a
// registry the one node builds everything.
def prepareImages() {
  if (!imageRegistry()) {
    onImageAgent {
      setImageRefs(runImages([platforms: '']))
    }
    return
  }
  def plats = arm64Consumers() ? 'linux/amd64,linux/arm64' : ''
  def missing = []
  onImageAgent {
    missing = missingImages(plats)
    if (!missing) {
      pullImages(plats)
    }
  }
  if (!missing) {
    return
  }
  echo 'heavy images missing from the registry: ' + missing.join(' ') + '; running ' + imagesJob()
  def both = arm64Consumers() ? 'linux/amd64,linux/arm64' : missingPlatform()
  build job: imagesJob(), wait: true, propagate: true,
        parameters: [string(name: 'REF', value: env.GIT_COMMIT ?: (env.BRANCH_NAME ?: 'main')),
                     string(name: 'PLATFORMS', value: both),
                     string(name: 'IMAGE_REGISTRY', value: imageRegistry()),
                     // this build's one dependency-cache decision, taken in Prepare: the images job uses it as it
                     // is (empty: the public index) and asks no health URL of its own
                     string(name: 'DEPS_PIP_INDEX_URL', value: env.CI_DEPS_PIP_INDEX_URL ?: ''),
                     string(name: 'DEPS_NPM_REGISTRY', value: env.CI_DEPS_NPM_REGISTRY ?: ''),
                     booleanParam(name: 'DEPS_DECIDED', value: true)]
  onImageAgent {
    missing = missingImages(plats)
    if (missing) {
      error('the images job ran but the registry still lacks: ' + missing.join(' '))
    }
    pullImages(plats)
  }
}

// Pulls the heavy images from the registry (never building one) and builds the tops on this node.
def pullImages(String plats) {
  withEnv(['RALPHD_L2_NO_BUILD=1']) {
    setImageRefs(runImages([platforms: plats]))
  }
}

// The heavy roles the registry does not serve yet (for this node's platform and `plats`); also
// remembers this node's platform (missingPlatform).
@Field def checkedPlatform = ''
def missingImages(String plats) {
  def out = runImages([mode: 'check', platforms: plats, heavy: true]).trim().split('\n')
  def missing = []
  for (int i = 0; i < out.size(); i++) {
    if (out[i].startsWith('missing=')) {
      missing << out[i].substring(8).trim()
    } else if (out[i].startsWith('platform=')) {
      checkedPlatform = out[i].substring(9).trim()
    }
  }
  return missing
}

def missingPlatform() {
  return checkedPlatform ?: 'linux/amd64'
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
      error('no ' + arch + ' wheelhouse was prepared for this node (' + env.NODE_NAME + '): every architecture a stage label spans needs a wheelhouse: a label naming agents of several lists them in EXTENDED_ARCHES or GATE_WORKER_ARCHES')
    }
    path = sh(returnStdout: true, script: locate).trim()
  }
  return path
}

// Every distinct label a configured stage of this build runs on: the shards' two label
// parameters, the fallback label when set, the image node, and the lanes' labels, plus the extended shards' label and
// the arm64 stages' ARM64_AGENT_LABEL only when the full matrix runs.
def stageLabels() {
  def labels = [agentLabel(), dockerAgentLabel(), imageAgentLabel()]
  if (fallbackLabel()) {
    labels << fallbackLabel()
  }
  // The gate workers (and each architecture they span): with AGENT_LABEL's own architecture, Prepare's,
  // that is every architecture a gate stage's label spans.
  if (gateWorkerLabel()) {
    labels << gateWorkerLabel()
    def workerArches = gateWorkerArches()
    for (int i = 0; i < workerArches.size(); i++) {
      labels << '(' + gateWorkerLabel() + ') && ' + workerArches[i]
    }
  }
  // The class settings (only the ones a gate or extended shard asks for), so Prepare prepares each wheelhouse.
  def classes = ['light', 'docker', 'heavy']
  for (int i = 0; i < classes.size(); i++) {
    if (classLabel(classes[i])) {
      labels << classLabel(classes[i])
    }
  }
  def lanes = GATE_LANES
  for (int i = 0; i < lanes.size(); i++) {
    labels << laneLabel(lanes[i])
  }
  if (env.CI_NIGHTLY == 'true' && extendedPlacementInUse()) {
    labels << extendedLabel()
    def arches = extendedArches()
    for (int i = 0; i < arches.size(); i++) {
      labels << '(' + extendedLabel() + ') && ' + arches[i]
    }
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

// Whether a selected extended shard asks for the `extended` placement class. When every selected one
// is placed on the gate's labels, the extended label (and its EXTENDED_ARCHES) is not a stage label,
// so the wheelhouses follow from the placement classes in use.
def extendedPlacementInUse() {
  for (int i = 0; i < extendedShards.size(); i++) {
    def s = extendedShards[i]
    if (s.placement != 'gate' && stageSelected([s.id, s.selection, 'extended'])) {
      return true
    }
  }
  return false
}

// The wheelhouse of each architecture the other stage labels run on, one node of each label
// (Prepare's own node did its own). A wheelhouse is built where it runs, in a container of
// PY_IMAGE for that architecture, so each architecture is prepared once, on a node of it, and
// stashed under its own name: a cold agent of any prepared architecture unstashes its own.
// A label spanning several architectures is visited once per EXTENDED_ARCHES entry as well.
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
      // A failed visit visits another node of the label once more (twoTries, as a shard retries); each
      // try's wait and work are bounded, the first by OTHER_WHEELHOUSE_MINUTES.
      twoTries(name: 'Prepare wheelhouse (' + label + ')', kind: 'wheelhouse', minutes: OTHER_WHEELHOUSE_MINUTES, boundFirst: true,
               label: { int attempt -> label }) { String nodeLabel ->
        timeout(time: OTHER_WHEELHOUSE_MINUTES, unit: 'MINUTES') {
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
  if (shard.ext) {
    return extendedCommand(shard)
  }
  def opts = '--shard-sizing --pids-limit=4096'
  def image = imageExpr('py')
  if (shard.docker) {
    opts += ' -v /var/run/docker.sock:/var/run/docker.sock'
    image = imageExpr('docker-tier')
  }
  return 'ci/jenkins-lane.sh ' + shard.id + ' ' + SHARD_MINUTES + ' ' + image + ' ' + opts +
         ' -- ci/jenkins-tier.sh shard ' + shard.id
}

// The health check a shard stage runs on its node before the shard, for the shard's class in its plan
// (ci/shard-plan.json, ci/extended-plan.json): a docker or heavy shard checks the daemon too, a light
// shard does not ask it. A class the check does not know fails the stage rather than run a weaker check.
def nodeHealthCommand(Map shard) {
  if (!(shard.shardClass in ['light', 'docker', 'heavy'])) {
    error('shard ' + shard.id + ' has no node-health class in its plan (got ' + shard.shardClass + ')')
  }
  return 'ci/node-health ' + shard.shardClass
}

// What an extended shard stage runs: the same lane wrapper around ci/jenkins-tier.sh extended <id>,
// sized by the plan's own resources (data, not the SHARD_* parameters of the gate's shards).
def extendedCommand(Map shard) {
  def opts = '--cpus=' + shard.cpus + ' --memory=' + shard.memory + ' --pids-limit=' + shard.pids
  if (shard.shm) {
    opts += ' --shm-size=' + shard.shm
  }
  if (shard.docker) {
    opts += ' -v /var/run/docker.sock:/var/run/docker.sock'
  }
  return 'ci/jenkins-lane.sh ' + shard.id + ' ' + shard.minutes + ' ' + imageExpr(shard.image) + ' ' + opts +
         ' -- ci/jenkins-tier.sh extended ' + shard.id
}

// A shard stage's bound, in minutes: the gate's SHARD_MINUTES, or an extended shard's own (the plan's
// resources.minutes).
def shardMinutes(Map shard) {
  return shard.ext ? shard.minutes : SHARD_MINUTES
}

// Whether a shard's stage takes the per-host L2 lock: the gate's docker shards always, an extended
// shard only when it builds an L2 stack (the plan's l2 flag) and EXTENDED_L2_LOCK is on.
def needsL2Lock(Map shard) {
  if (shard.ext) {
    return shard.l2 && params.EXTENDED_L2_LOCK != false
  }
  return shard.docker
}

// The per-node IO exclusion of the stages that declare an IO class (the extended plan's io, a docker gate
// shard's heavy-io, the Browser gate lane's latency-sensitive), wherever they land. A heavy-io shard (it drives a
// docker host: sibling containers whose disk traffic no lane cgroup caps) holds one slot of its node,
// the one its executor names, so heavy-io shards still share a node; a latency-sensitive shard (a
// browser) holds every slot of its node at once, so it never runs beside a heavy-io shard there and
// waits for the ones already running. Slots are ephemeral lockable resources, one set per node, never
// build-wide: builds and jobs alike see them. A busy stage (a gate unit or component shard, Lint: CPU-heavy)
// holds one slot like a heavy-io one, but only on a gate worker (onGateWorker), so a browser shard never
// shares a worker with gate work (proof build 38) while the gate's own nodes keep Browser gate beside it.
@Field def IO_SLOTS = 16

def ioExclusion(Map shard, Closure body) {
  def slot = 'ralphd-io-' + env.NODE_NAME + '-'
  if (shard.io == 'heavy-io' || (shard.io == 'busy' && onGateWorker())) {
    lock(resource: slot + (((env.EXECUTOR_NUMBER ?: '0') as int) % IO_SLOTS)) {
      body()
    }
  } else if (shard.io == 'latency-sensitive') {
    def rest = []
    for (int i = 1; i < IO_SLOTS; i++) {
      rest << [resource: slot + i]
    }
    lock(resource: slot + 0, extra: rest) {
      body()
    }
  } else {
    body()
  }
}

// Whether this stage's node is one of the gate workers: GATE_WORKER_LABEL evaluated against the node's
// labels (NODE_LABELS). A gate worker that is also one of the gate's own nodes counts as a worker.
def onGateWorker() {
  def workers = gateWorkerLabel()
  return workers ? labelMatches(workers, (env.NODE_LABELS ?: '').trim().split(/\s+/) as List) : false
}

// A label expression's truth for a node carrying `have`: names, !, &&, || and parentheses. An expression
// with anything else (->, <->, a quoted name) counts as a match, so the stage takes the slot.
@NonCPS
def labelMatches(String expr, List have) {
  def s = ' ' + expr + ' '
  for (op in ['(', ')', '&&', '||', '!']) {
    s = s.replace(op, ' ' + op + ' ')
  }
  def toks = s.trim().split(/\s+/) as List
  def pos = [0]
  def v = labelOr(toks, pos, have)
  return (v == null || pos[0] != toks.size()) ? true : v
}

@NonCPS
def labelOr(List toks, List pos, List have) {
  def v = labelAnd(toks, pos, have)
  while (v != null && pos[0] < toks.size() && toks[pos[0]] == '||') {
    pos[0] = pos[0] + 1
    def w = labelAnd(toks, pos, have)
    v = (w == null) ? null : (v || w)
  }
  return v
}

@NonCPS
def labelAnd(List toks, List pos, List have) {
  def v = labelNot(toks, pos, have)
  while (v != null && pos[0] < toks.size() && toks[pos[0]] == '&&') {
    pos[0] = pos[0] + 1
    def w = labelNot(toks, pos, have)
    v = (w == null) ? null : (v && w)
  }
  return v
}

@NonCPS
def labelNot(List toks, List pos, List have) {
  if (pos[0] >= toks.size()) {
    return null
  }
  def t = toks[pos[0]]
  pos[0] = pos[0] + 1
  if (t == '!') {
    def v = labelNot(toks, pos, have)
    return v == null ? null : !v
  }
  if (t == '(') {
    def v = labelOr(toks, pos, have)
    if (v == null || pos[0] >= toks.size() || toks[pos[0]] != ')') {
      return null
    }
    pos[0] = pos[0] + 1
    return v
  }
  if (t in [')', '&&', '||'] || t.contains('->') || t.contains('"')) {
    return null
  }
  return have.contains(t)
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
  // A second try stashes under the same name, which replaces the first try's results: listed once.
  if (!stashNames.contains(name)) {
    stashNames << name
  }
}

// One stage of the plan: its own node, checkout, clean workspace, venv and one shard,
// its junit and its coverage file (named by the shard id) stashed in `finally`. twoTries
// wraps the node block alone: an infrastructure failure runs this shard once more on another node (a test
// failure does not), and the second try's stash and result are the ones the controller reads. Stages are
// generated from the plan, never written by hand. stage() is the closure's first step, before
// catchError and before twoTries asks for a node: parallel branches advance one CPS step at a time,
// so every branch, run or skipped (skippedBranch), must reach stage() on the same step for the
// stages to be created in the map's order, never in the order agents come free. A stage view then
// shows the same stages in the same order every build, and a retry runs inside the same stage.
def shardBranch(Map shard) {
  return {
    stage(shard.id) {
      catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {
        // One label per try: the node() it asks for and the event-wait scale of that class, so a
        // retry on FALLBACK_AGENT_LABEL takes the fallback class's scale, not the first try's.
        twoTries(name: shard.id, minutes: shardMinutes(shard),
                 label: { int attempt -> shardAttemptLabel(shard, attempt) }) { String nodeLabel ->
            // Per-shard names, so another shard on this host never reaps this one's containers.
            withEnv(['BUILD_TAG=' + env.BUILD_TAG + '-' + shard.id,
                     'RALPHD_RUN_ID=' + env.RALPHD_RUN_ID + '-' + shard.id,
                     'RALPHD_TEST_WAIT_SCALE=' + stageWaitScale(nodeLabel),
                     'SHARD_CPUS=' + (params.SHARD_CPUS ?: ''),
                     'SHARD_MEMORY=' + (params.SHARD_MEMORY ?: ''),
                     'SHARD_WORKERS=' + (params.SHARD_WORKERS ?: '')]) {
              // One line per try, so the scale a site or param sets is readable off the log.
              echo "ralphd: wait scale ${env.RALPHD_TEST_WAIT_SCALE} on ${env.NODE_NAME} (label ${nodeLabel})"
              def run = {
                try {
                  timeout(time: shardMinutes(shard), unit: 'MINUTES') {
                    checkout scm
                    // The health of the node first (ci/node-health, docs/ci.md "Node health"), before the reap
                    // that asks the daemon: a daemon that does not answer, a full disk or memory, a throttled
                    // dockerd fails this try now, with status 75.
                    sh nodeHealthCommand(shard)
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
              // Inside the L2 lock when there is one: the L2 lock first, then the IO slots, always.
              def work = run
              run = { ioExclusion(shard, work) }
              if (needsL2Lock(shard)) {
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

// A fixed lane (lint, the browser lanes, the full matrix's e2e lane): the same shape as a shard's,
// stage() its first step.
def laneBranch(Map lane) {
  return {
    stage(lane.name) {
      catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {
        twoTries(name: lane.name, kind: (lane.id == 'lint' ? 'lint' : 'shard'), minutes: lane.minutes, label: { int attempt -> laneLabel(lane) }) { String nodeLabel ->
            withEnv(['BUILD_TAG=' + env.BUILD_TAG + '-' + lane.id,
                     'RALPHD_RUN_ID=' + env.RALPHD_RUN_ID + '-' + lane.id,
                     'RALPHD_TEST_WAIT_SCALE=' + stageWaitScale(nodeLabel)]) {
              echo "ralphd: wait scale ${env.RALPHD_TEST_WAIT_SCALE} on ${env.NODE_NAME} (label ${nodeLabel})"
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
              // Inside the L2 lock when there is one: the L2 lock first, then the IO slots, always.
              def work = run
              run = { ioExclusion(lane, work) }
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

// Why a Gate stage does not run in this build ('' when it does): Prepare failed, the full matrix
// is off (an extended shard outside EXTENDED and the nightly timer), or ONLY_STAGES leaves it out.
// `names` are the stage's id, its selection and its group, as stageSelected reads them.
def outOfScope(List names, boolean ext) {
  if (env.PREPARE_FAILED == 'true') {
    return 'Prepare failed'
  }
  if (ext && env.CI_NIGHTLY != 'true') {
    return 'the full matrix is off'
  }
  if (!stageSelected(names)) {
    return 'ONLY_STAGES does not select it'
  }
  return ''
}

// A Gate stage this build does not run: declared all the same, stage() its first step as in
// shardBranch and laneBranch, so every build shows the same stages in the same order, with a body
// that only says why it was skipped. (Utils.markStageSkippedForConditional
// would draw it as skipped, but it is not on the sandbox's allow list.)
def skippedBranch(String name, String why) {
  return {
    stage(name) {
      echo 'skipped: not in this build\'s scope (' + why + ')'
    }
  }
}

pipeline {
  agent none

  options {
    ansiColor('xterm')
    timestamps()
    // Builds are kept by age (14 days); a branch other than main also keeps at most 10 builds.
    buildDiscarder(logRotator(daysToKeepStr: '14', numToKeepStr: env.BRANCH_NAME == 'main' ? '' : '10'))
    timeout(time: 420, unit: 'MINUTES')   // ceiling; shards and lanes carry their own
    // One build of a branch at a time: a newer one queues behind it (the agents and the L2 locks
    // are shared, and a stage view reads one build's stages after another's).
    disableConcurrentBuilds()
    // This job's next build of a branch reads allure-history/ (the pattern
    // matches the copier's absolute name).
    copyArtifactPermission('/ralphd/ci/*')
  }

  parameters {
    booleanParam(name: 'EXTENDED', defaultValue: false,
                 description: 'Full matrix: also run the extended shards (every e2e and browser node the gate does not run, ci/extended-plan.json), and build the arm64 image and run an arm64 worker when ARM64_AGENT_LABEL names an agent')
    string(name: 'ONLY_STAGES', defaultValue: '',
           description: 'Run only these stages (Prepare always runs): comma or space separated shard ids (e2e-ext-03, unit-02), selections (unit, component, e2e-gate, e2e-ext, browser-ext), lane ids (lint, browser-gate), arm64-image, arm64-worker, or the groups gate, extended, arm64, risky. Naming an extended or arm64 stage turns the full matrix on. Empty: every stage the build runs anyway')
    string(name: 'EXTENDED_AGENT_LABEL', defaultValue: '',
           description: 'Agent label, or label expression naming several workers, of the extended shards. Empty: the same as DOCKER_AGENT_LABEL. With more than one docker daemon set IMAGE_REGISTRY too, or a worker without the Prepare-built images fails its shard saying so')
    string(name: 'LIGHT_LABEL', defaultValue: '',
           description: 'Agent label of the light shard class (the unit and component shards and the light extended shards; the fixed lanes such as Lint keep their own labels). Empty: the site default (RALPHD_CI_LIGHT_LABEL), else the label the shard had before classes (AGENT_LABEL, plus GATE_WORKER_LABEL for a unit or component shard; EXTENDED_AGENT_LABEL for an extended shard placed on extended)')
    string(name: 'DOCKER_LABEL', defaultValue: '',
           description: 'Agent label of the docker shard class (the shards that drive a docker host). Empty: the site default (RALPHD_CI_DOCKER_LABEL), else DOCKER_AGENT_LABEL for a gate shard and for an extended shard the plan places on gate, EXTENDED_AGENT_LABEL for an extended shard placed on extended')
    string(name: 'HEAVY_LABEL', defaultValue: '',
           description: 'Agent label of the heavy shard class (a recorded peak memory or CPU above the light budget). Empty: the site default (RALPHD_CI_HEAVY_LABEL), else the label the shard had before classes')
    string(name: 'MUTATION_LABEL', defaultValue: '',
           description: 'Agent label of the mutation shard class (ralphd/mutation). Empty: the site default (RALPHD_CI_MUTATION_LABEL), else the heavy class label')
    string(name: 'GATE_WORKER_LABEL', defaultValue: '',
           description: 'Extra workers the gate unit and component shards and lint may also run on, a label or expression of any architecture; each asks for (its own label) || (this). The e2e-gate shards and Browser gate keep their own labels. Empty: the site default (RALPHD_CI_GATE_WORKER_LABEL), else none')
    string(name: 'GATE_WORKER_ARCHES', defaultValue: '',
           description: 'The architecture agent labels GATE_WORKER_LABEL spans when it names agents of several: Prepare prepares a wheelhouse on a node of each. Empty: the site default (RALPHD_CI_GATE_WORKER_ARCHES), else one architecture')
    string(name: 'GATE_WORKER_WAIT_SCALE', defaultValue: '',
           description: 'The event-wait scale (AGENT_WAIT_SCALE) of any shard or lane on a node GATE_WORKER_LABEL matches, gate or extended. Empty: the site default (RALPHD_CI_GATE_WORKER_WAIT_SCALE), else the scale of the extended agents class')
    string(name: 'EXTENDED_ARCHES', defaultValue: '',
           description: 'The architecture agent labels EXTENDED_AGENT_LABEL spans when it names agents of several (for example amd64 arm64): Prepare prepares a wheelhouse on a node of each. Empty: the site default (RALPHD_CI_EXTENDED_ARCHES), else one architecture')
    booleanParam(name: 'EXTENDED_L2_LOCK', defaultValue: true,
                 description: 'Serialise the extended shards that build an L2 stack (about 8 GB of sibling containers each) per node, with the gate e2e shards, on the ralphd-l2-<node> lock. Off: they run as many at a time as the node has executors, so size the workers to hold that')
    string(name: 'ARM64_AGENT_LABEL', defaultValue: '',
           description: 'Agent label of an arm64 agent: the full matrix also builds container/Dockerfile there and runs a worker through registration and a stub job. Empty: no arm64 checks')
    string(name: 'AGENT_LABEL', defaultValue: '',
           description: 'Agent label of the stages that need no docker host of their own: the unit and component shards, lint, the controller. Empty: the site default (RALPHD_CI_AGENT_LABEL), else the dedicated label')
    string(name: 'DOCKER_AGENT_LABEL', defaultValue: '',
           description: 'Agent label of the stages that drive a docker host: the e2e-gate shards, E2E full, and of the one node Prepare builds the images on (the browser lanes queue there too while IMAGE_REGISTRY is empty). Empty: the same as AGENT_LABEL')
    string(name: 'FALLBACK_AGENT_LABEL', defaultValue: '',
           description: 'Agent label a shard asks for on its one more try after its first try failed (the first try is always its own label); the retry also excludes the node the first try failed on. Empty: the retry asks for the shard own label again, without that node. Name agents that carry what the shard needs (a docker host for the e2e-gate shards)')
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
    string(name: 'DOCKER_CREDENTIALS_ID', defaultValue: 'dockerhub-pull',
           description: 'Jenkins username/password credential (a pull-only Docker Hub token) every node logs in with so shared-address agents avoid the anonymous pull limit. Empty: anonymous pulls. A credential this Jenkins lacks is reported and the build goes on anonymously')
    string(name: 'IMAGE_REGISTRY', defaultValue: '',
           description: 'Registry the Prepare stage pushes its ImageSet images to and other agents pull them from. Empty: nothing is pushed, the images live in the daemon of the one node Prepare built them on, and the stages that run them queue on DOCKER_AGENT_LABEL')
    string(name: 'WHEELHOUSE_DIR', defaultValue: '',
           description: 'Directory the dependency wheelhouses are cached under on each agent, outside the job workspace (every node block removes its workspace when it ends). Empty: a .ralphd-wheelhouse directory beside the agent job workspaces')
    string(name: 'DEPS_PIP_INDEX_URL', defaultValue: '',
           description: 'The pip index of the site dependency cache the wheelhouse and the images build from. Empty: the site default (RALPHD_CI_PIP_INDEX_URL), else the public index')
    string(name: 'DEPS_NPM_REGISTRY', defaultValue: '',
           description: 'The npm registry of the site dependency cache the images build from. Empty: the site default (RALPHD_CI_NPM_REGISTRY), else the public registry')
    string(name: 'DEPS_HEALTH_URL', defaultValue: '',
           description: 'A URL that answers 2xx while the dependency cache is up. Prepare asks it once; anything else uses the public indexes for the whole build. Empty: the site default (RALPHD_CI_DEPS_HEALTH_URL), else a configured cache is used unchecked')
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
      // No stage agent: Prepare takes a node for each step and gives it back before the next, so the
      // images job it may wait on (prepareImages) never waits for an executor this build is holding.
      agent none
      steps {
        script {
          // A Prepare that fails ends the build red, but not here: the stage is marked failed, and Gate
          // still declares every stage it knows from the plans, each skipped ("Prepare failed"), so a
          // stage view keeps its columns. PREPARE_FAILED stays true until Prepare's last step passed.
          env.PREPARE_FAILED = 'true'
          catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {
            // A failed step runs once more on another node of the label (twoTries), as a shard does. The plans
            // are read into lists of their own and set whole, so the retry never doubles a shard, and a retry
            // that fails before it reads them keeps the first try's.
            twoTries(name: 'Prepare', kind: 'prepare', minutes: PREPARE_MINUTES, label: { int attempt -> agentLabel() }) { String nodeLabel ->
              timeout(time: PREPARE_MINUTES, unit: 'MINUTES') {
                env.GIT_COMMIT = checkout(scm).GIT_COMMIT
                def nightly = params.EXTENDED || selectionNamesFullMatrix() || !currentBuild.getBuildCauses('hudson.triggers.TimerTrigger$TimerTriggerCause').isEmpty()
                env.CI_NIGHTLY = nightly ? 'true' : 'false'
                // The scripts read the registry from the environment: the site default reaches them as the parameter does.
                env.IMAGE_REGISTRY = imageRegistry()
                // The docker tier tags its images ralphd:test-<RALPHD_RUN_ID>.
                env.RALPHD_RUN_ID = 'ci-' + env.BUILD_TAG.toLowerCase().replaceAll('[^a-z0-9_.-]', '-')
                if (nightly) {
                  currentBuild.description = 'nightly'
                }
                // The workspace persists between builds: hand back what the last
                // one's containers wrote, then start from the checkout alone.
                sh 'ci/jenkins-reap.sh'
                sh 'git clean -ffdxq'
                // The plans first, before the wheelhouse and the images, so a later failure still leaves Gate
                // every stage name. The gate's shards, from the checked-in plan (cut again when
                // SHARD_TARGET_SECONDS or SHARD_COUNT is set).
                def gate = []
                def lines = sh(returnStdout: true, script: 'ci/jenkins-plan.sh "$PY_IMAGE"').trim().split('\n')
                for (int i = 0; i < lines.size(); i++) {
                  def f = lines[i].trim().split('\t')
                  if (f.size() < 6 || !(f[0] ==~ /[a-z0-9][a-z0-9-]*/)) {
                    error('the shard plan printed a line that is not a shard: ' + lines[i])
                  }
                  // a docker gate shard drives a docker host: heavy-io; a unit or component shard is CPU-heavy:
                  // busy, a slot only on a gate worker (ioExclusion)
                  gate << [id: f[0], selection: f[1], labelParameter: f[2], docker: f[3] == 'true', seconds: f[4],
                           io: f[3] == 'true' ? 'heavy-io' : 'busy', shardClass: f[5]]
                }
                // The full matrix's extended shards, from ci/extended-plan.json: the gate's complement. Read on
                // every build, so Gate declares them all; they run only when the full matrix is on.
                def full = []
                def ext = sh(returnStdout: true, script: 'ci/jenkins-plan.sh "$PY_IMAGE" extended').trim().split('\n')
                for (int i = 0; i < ext.size(); i++) {
                  def f = ext[i].trim().split('\t')
                  if (f.size() < 15 || !(f[0] ==~ /[a-z0-9][a-z0-9-]*/)) {
                    error('the extended plan printed a line that is not a shard: ' + ext[i])
                  }
                  full << [id: f[0], selection: f[1], labelParameter: f[2], docker: f[3] == 'true', seconds: f[4],
                           l2: f[5] == 'true', image: f[6], cpus: f[7], memory: f[8], shm: f[9] == '-' ? '' : f[9],
                           pids: f[10], minutes: f[11] as int, placement: f[12], io: f[13], shardClass: f[14], ext: true]
                }
                planShards = gate
                allExtendedShards = full
                extendedShards = nightly ? full : []
                echo planShards.size() + ' shards in the plan'
                echo allExtendedShards.size() + ' extended shards in the plan' + (nightly ? '' : ' (declared, not run: the full matrix is off)')
                // A selection naming nothing this build knows is a typing mistake, never a green empty build.
                def known = ['gate', 'extended', 'arm64', 'risky', 'arm64-image', 'arm64-worker']
                for (int i = 0; i < GATE_LANES.size(); i++) {
                  known << GATE_LANES[i].id
                }
                def planned = planShards + allExtendedShards
                for (int i = 0; i < planned.size(); i++) {
                  known << planned[i].id
                  known << planned[i].selection
                }
                def named = onlyStages()
                def unknown = []
                for (int j = 0; j < named.size(); j++) {
                  if (!known.contains(named[j])) {
                    unknown << named[j]
                  }
                }
                if (unknown) {
                  error('ONLY_STAGES names ' + unknown + ', which no stage of this build answers to; known: ' + known.unique())
                }
                // One health check per build decides which indexes the wheelhouse and the images use.
                decideDepsCache()
                // The wheelhouse, once per dependency-lock hash and architecture (ci/wheelhouse.py), cached
                // at WHEELHOUSE_DIR and stashed (one stash per architecture) for stages on agents without that path.
                env.WHEELHOUSE_LOCK = sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh lock').trim()
                sh 'ci/jenkins-wheelhouse.sh build'
                sh 'ci/jenkins-wheelhouse.sh stage'
                stash name: sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh stash-name').trim(),
                      includes: sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh stash-includes').trim()
                env.PREPARE_ARCH = sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh arch').trim()
              }
            }
            // Outside any node from here: each step takes a node of its own label and releases it.
            // The same wheelhouse, on one node of each other stage label, so an agent of another
            // architecture has a wheelhouse built for it.
            def prepared = [:]
            prepared[env.PREPARE_ARCH] = true
            prepareOtherWheelhouses(prepared)
            // Every image, once per build, through ImageSet (ci/jenkins-images.sh), on nodes of the image
            // label. The stages that run them queue there, or pull them from IMAGE_REGISTRY.
            prepareImages()
            env.PREPARE_FAILED = 'false'
          }
          if (env.PREPARE_FAILED == 'true') {
            echo 'Prepare failed: Gate declares the ' + (planShards.size() + allExtendedShards.size() + GATE_LANES.size()) +
                 ' stages it knows, each skipped, and the build ends FAILURE'
          }
        }
      }
    }

    // The gate, its extended shards and the arm64 stages run side by side: the arm64 image build is
    // the cheapest check in the matrix and fails within minutes instead of after the e2e and browser
    // lanes. (The stage names inside are what a stage view shows.)
    stage('Checks') {
      parallel {
        stage('Gate') {
          steps {
            script {
              def branches = [:]
              // Every stage any build of this commit can run, declared in one fixed order, whether
              // or not this build runs it (outOfScope, skippedBranch): the extended shards (the plan
              // lists the longest first), then the gate's lanes and shards. All start together,
              // beside the Arm64 stage.
              for (int i = 0; i < allExtendedShards.size(); i++) {
                def why = outOfScope([allExtendedShards[i].id, allExtendedShards[i].selection, 'extended'], true)
                branches[allExtendedShards[i].id] = why ? skippedBranch(allExtendedShards[i].id, why) : shardBranch(allExtendedShards[i])
              }
              for (int i = 0; i < GATE_LANES.size(); i++) {
                if (GATE_LANES[i].first) {
                  def why = outOfScope([GATE_LANES[i].id, 'gate'], false)
                  branches[GATE_LANES[i].name] = why ? skippedBranch(GATE_LANES[i].name, why) : laneBranch(GATE_LANES[i])
                }
              }
              for (int i = 0; i < planShards.size(); i++) {
                def why = outOfScope([planShards[i].id, planShards[i].selection, 'gate'], false)
                branches[planShards[i].id] = why ? skippedBranch(planShards[i].id, why) : shardBranch(planShards[i])
              }
              for (int i = 0; i < GATE_LANES.size(); i++) {
                if (!GATE_LANES[i].first) {
                  def why = outOfScope([GATE_LANES[i].id, 'gate'], false)
                  branches[GATE_LANES[i].name] = why ? skippedBranch(GATE_LANES[i].name, why) : laneBranch(GATE_LANES[i])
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
        // time fails the stage and the build, and the worker still runs and is reported. A step
        // runs when ONLY_STAGES is empty or names it (arm64-image, arm64-worker) or the arm64 group.
        stage('Arm64 image') {
          when {
            beforeAgent true
            allOf {
              environment name: 'CI_NIGHTLY', value: 'true'
              expression { env.PREPARE_FAILED != 'true' }
              expression { params.ARM64_AGENT_LABEL?.trim() }
              expression { stageSelected(['arm64-image', 'arm64-worker', 'arm64']) }
            }
          }
          agent { label "${params.ARM64_AGENT_LABEL}" }
          steps {
            script {
              withDockerAuth {
                sh 'ci/jenkins-reap.sh'
                sh 'git clean -ffdxq'
                if (stageSelected(['arm64-image', 'arm64'])) {
                  catchError(buildResult: 'FAILURE', stageResult: 'FAILURE') {
                    timeout(time: 30, unit: 'MINUTES') {
                      sh 'ci/jenkins-arm64-image.sh'
                    }
                  }
                }
                if (stageSelected(['arm64-worker', 'arm64'])) {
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
            }
          }
          // The stage agent's job workspace goes when the stage ends, as every node block's does.
          post {
            cleanup {
              script {
                cleanJobWorkspace()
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
      when {
        beforeAgent true
        expression { env.PREPARE_FAILED != 'true' && (stageSelected(['risky']) || onlyStages().isEmpty()) }
      }
      agent { label agentLabel() }
      steps {
        script {
          withDockerAuth {
            timeout(time: 10, unit: 'MINUTES') {
              catchError(buildResult: 'UNSTABLE', stageResult: 'UNSTABLE') {
                sh 'ci/jenkins-risky.sh "$PY_IMAGE"'
              }
            }
          }
        }
      }
      // The stage agent's job workspace goes when the stage ends, as every node block's does.
      post {
        cleanup {
          script {
            cleanJobWorkspace()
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
        authNode(agentLabel(), {}) {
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
          // Gate shards plus extended shards: full proof is both, each counted once. A shard a
          // selection left out never ran and is not counted.
          def passed = 0
          def total = 0
          def every = planShards + extendedShards
          for (int i = 0; i < every.size(); i++) {
            if (!stageSelected([every[i].id, every[i].selection, every[i].ext ? 'extended' : 'gate'])) {
              continue
            }
            total++
            if (shardResults[every[i].id] == 'passed') {
              passed++
            }
          }
          echo passed + '/' + total + ' shards passed'
          catchError(buildResult: 'UNSTABLE', stageResult: 'FAILURE') {
            withEnv(['WHEELHOUSE=' + wheelhousePath()]) {
              sh 'ci/jenkins-coverage.sh "$PY_IMAGE"'
            }
          }
          copyArtifacts projectName: env.JOB_NAME, selector: lastCompleted(), filter: 'allure-history/**',
                        target: 'previous', optional: true, fingerprintArtifacts: false
          // Every failed try (twoTries), one tab-separated line each: stage, the node it failed on, the node the
          // block then passed on ('' when it did not), the error, the class (infrastructure or test), the reason
          // (ci/failure_class.py), the try (1 or 2) and `excluded` when the node joined the build's exclusion list
          // (it failed its health check or lost its agent). ci/jenkins-report.sh lists them in the CI summary.
          def retried = []
          for (int i = 0; i < failedTries.size(); i++) {
            def r = failedTries[i]
            retried << r.stage + '\t' + r.node + '\t' + r.retry + '\t' + r.error.replace('\t', ' ') + '\t' + r.cls +
                       '\t' + r.reason.replace('\t', ' ') + '\t' + r.attempt + '\t' + (r.excluded ? 'excluded' : '')
          }
          writeFile file: 'retried.tsv', text: retried ? retried.join('\n') + '\n' : ''
          echo retried ? 'failed tries (a stage with a node in its third column passed on a second try, on another agent):\n' + retried.join('\n') : 'no try failed'
          catchError(buildResult: 'UNSTABLE', stageResult: 'FAILURE') {
            // The Allure CLI is cached beside the job workspaces, not in the one this node block removes.
            withEnv(['ALLURE_TOOL_CACHE=' + agentCacheDir('.ralphd-allure-tool-cache')]) {
              sh 'ci/jenkins-report.sh previous/allure-history'
            }
          }
          junit testResults: 'junit/*.xml', allowEmptyResults: true,
                skipMarkingBuildUnstable: true, skipPublishingChecks: true
          publishHTML([reportName: 'Allure', reportDir: 'allure-report', reportFiles: 'index.html',
                       keepAll: false, alwaysLinkToLastBuild: true, allowMissing: true])
          publishHTML([reportName: 'CI summary', reportDir: 'ci-summary', reportFiles: 'index.html',
                       keepAll: false, alwaysLinkToLastBuild: true, allowMissing: true])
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
              def countLines = readFile('ci-summary/counts.txt').split('\n') as List
              for (int n = 0; n < countLines.size(); n++) {
                def line = countLines[n]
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
            // A flake stays visible: each stage that passed only on its retry, on the build page and in its
            // description. The build result is left as it is.
            if (retriedStages) {
              def items = []
              def names = []
              for (int i = 0; i < retriedStages.size(); i++) {
                def r = retriedStages[i]
                names << r.stage
                items << htmlText(r.stage + ': failed on ' + r.failed + ' (' + r.error + '), passed on ' + r.node)
              }
              addSummary(icon: 'symbol-warning-outline plugin-ionicons-api',
                         text: 'Retried, passed only on a second try on another agent: ' + items.join('; '))
              currentBuild.description = (currentBuild.description ? currentBuild.description + '; ' : '') +
                                         'retried: ' + names.join(', ')
            }
            // A node the build kept out of its later node requests, with the reason, on the build page too.
            if (excludedNodes) {
              def kept = []
              for (int i = 0; i < excludedNodes.size(); i++) {
                def x = excludedNodes[i]
                kept << htmlText(x.node + ' (' + x.stage + ': ' + x.reason + ')')
              }
              addSummary(icon: 'symbol-warning-outline plugin-ionicons-api',
                         text: 'Excluded from the rest of the build: ' + kept.join('; '))
            }
          }
          archiveArtifacts artifacts: 'ci-summary/**, allure-history/**, junit/**, coverage/report.txt, coverage/coverage.xml, coverage/areas.json, .lanes/*/evidence/**',
                           allowEmptyArchive: true
        }
      }
    }
    // Every build posts one Telegram message, with the result, failed stage,
    // commit and test counts. Only a red or aborted main or nightly build
    // makes a sound; everything else arrives silently. It needs a node (curl).
    cleanup {
      script {
        authNode(agentLabel(), {}) {
          // The commit subject notifyTelegram reads comes from a checkout; the controller's went with its node
          // block. This node block's own workspace is removed after the message, last of all (authNode).
          try {
            checkout scm
          } catch (err) {
            echo 'no checkout for the Telegram message (' + err + ')'
          }
          def watched = env.BRANCH_NAME == 'main' || env.CI_NIGHTLY == 'true'
          notifyTelegram(notifyOn: 'ALL', silent: watched ? null : true,
                         extra: env.CI_NIGHTLY == 'true' ? 'nightly' : null)
        }
      }
    }
  }
}
