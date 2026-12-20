// The mutation pipeline of ralphd: the pipeline of the site's mutation job (the job `ralphd/mutation`;
// see docs/ci.md "The mutation job" and docs/testing.md "Mutation testing").
//
// It measures, for each area, how many of the area's mutants (small deliberate changes to its source) the
// unit and component tests kill, sharded across nodes. It runs only when someone asks for a build with
// buildWithParameters: never in the gate, the extended matrix or the nightly run, and never on the machine
// that drives a ralphd run. The stage list is the same for every build, whatever the parameters:
//
//   Validate  the parameters, checked in seconds (ci/mutation.py validate): a bad AREAS, MODE, SEED, BASE,
//             BEFORE, SHA or SHARD_MINUTES fails the build here, naming the parameter
//   Prepare   one node of the mutation class: every area's mutants (a sample, or the functions changed since
//             BASE), one test map for all of them, and the shards (ci/mutation.py plan); the prepared trees
//             are stashed. With BEFORE, the before build's mutation/<area>.json files are fetched first
//             (ci/mutation.py before names their commit), and every area's mutants are exactly the before
//             file's ids plus, in full, those of the functions changed since that commit

//   Shards    PARALLEL: one branch per shard, each on a node of the mutation class, run with twoTries; a
//             node runs at most one shard at a time, whatever its executor count: one of this build
//             (shardNode), and no other build's, as one build of the job runs at a time
//             (disableConcurrentBuilds); a node stays claimed until Jenkins has freed the executor its
//             shard held (executorReleased), and the build never holds two executors of one node; the plan
//             sizes every shard for the class's slowest node (SLOWEST_NODE_FACTOR), and every try of a shard
//             ends by removing what it left on its node (cleanShard, ci/jenkins-shard-clean.sh), once its
//             result is stashed, its failure classified, or its checkout failed
//   Merge     one scored mutation/<area>.json per area (ci/mutation.py finalize), archived. With BEFORE each
//             also holds the paired comparison with the before build's file and its section of changed
//             functions, and the build fails when any area fails
//
// The shards are not stages: how many there are depends on the parameters, so they are the branches of one
// parallel step inside Shards, named by shard id. The node class: RALPHD_CI_MUTATION_LABEL, else the heavy
// label (RALPHD_CI_HEAVY_LABEL, else what the extended shards ask for); each also a build parameter. Every node
// block has the same bounded second try on another node as the gate's (twoTries), except that a request the
// tools refuse (exit status 2: a shard budget that cannot hold, a bad area) is not retried: it fails the same
// way on every node, and so is a failed try that ci/failure_class.py classes as a test failure. A shard that
// stalls on memory, or stops itself because its disk is running out (`disk budget exceeded`), exits 75
// (ci/mutation.py shard) and runs again elsewhere, as does a try that failed by `No space left on device`; the
// retry line names the node and the reason. A node that fails ci/node-health or whose agent is lost (Jenkins' own
// judgement: judgedAgentLoss) in any stage, Validate, Prepare, a shard, Merge or the post step's record (the blocks
// outside twoTries through keptOutBlock), is a failed try on the record and is excluded from every later node
// request of the build for the rest of it, alike (excludedNodes, excludeNode), the plain label being asked
// only once the exclusions left nothing placed within RETRY_AGENT_MINUTES; every failed try, retried or not, is a
// line of retried.tsv with its class and reason (a block outside twoTries that fails for another reason than its
// agent is a line too, class `failed`, `refused` or `aborted`, and excludes no node), and the build page and log
// name each excluded node. An agent lost under a helper of a block that logs its own errors (the cleanups, the
// Docker Hub login, the dependency-cache health check) is the same lost agent, judged by Jenkins' own agent()
// condition (lostAgentIn); an ordinary error of such a helper is logged and the build goes on. Each shard branch first runs ci/node-health on its
// node with the disk the plan says the shard holds at its peak (NODE_EXTRA_DISK_GB): a node without it fails in
// seconds.
// The agents provide only the docker daemon, the docker CLI, git and a POSIX sh, as for the gate.
import groovy.transform.Field

// What the Shards stage runs, from the plan Prepare made: [id:, area:, start:, count:, seconds:, peakDisk:] per shard.
@Field def planShards = []
// The areas that have shards (an area with no mutants has none), and the stashes holding shard results.
@Field def shardAreas = []
@Field def resultStashes = []
// [stage:, failed:, node:, error:] per node block that passed only on its second try (error: the class and
// reason ci/failure_class.py gave the failed try, then Jenkins' own first line).
@Field def retriedStages = []
// [node:, stage:, reason:] per node the build keeps out of its later node requests (excludeNode): it failed
// ci/node-health or its agent was lost. The list holds for the rest of the build, whichever shard asks next.
@Field def excludedNodes = []
// [stage:, attempt:, node:, retry:, error:, cls:, reason:, excluded:] per failed try of a node block, whether it
// was run again or not (retry: the node the block then passed on, else ''): the rows of retried.tsv.
@Field def failedTries = []

// Prepare's bound, in minutes: the venv, every area's generation, the one coverage run of the test map.
@Field def PREPARE_MINUTES = 180
// The wait scale (RALPHD_TEST_WAIT_SCALE, which multiplies every test's 120 s bound, docs/testing.md) of
// the Prepare lane. Its coverage run traces the unit and component layers with a context per test, eight
// workers to a node, and a repository-scanning test then takes over 116 s where the gate's shard takes
// a few seconds; pytest-timeout ends a test that overruns by killing its worker, and with it the run.
// The scale is the sanctioned way to give a slow agent more time: no test states a longer bound.
@Field def PREPARE_WAIT_SCALE = '4'
// The wait scale of every shard lane, its clean pass and its mutants alike. A shard sizes its children for the
// whole node, and a fixed wait in a test (the hub's 60 s for `ralphctl ui` to print its port, or for a `ralphctl`
// subprocess to answer) ran out on such a node in build 30's clean passes, on every node of the class. The
// clean pass and the mutants run at the same scale, so a mutant's run waits exactly as long as the clean one did.
@Field def SHARD_WAIT_SCALE = '4'
// How long the second try of a node block waits for a node other than the one that failed, on top of its bound.
@Field def RETRY_AGENT_MINUTES = 20
// Validate and Merge are short: a node of agentLabel() (the site's agent label), bounded.
@Field def SMALL_STEP_MINUTES = 30
// The head of the error a node request fails with when Jenkins judged its failure a lost agent (judgedAgentLoss).
@Field def AGENT_LOST_MARK = 'ralphd agent-lost: '
// The head of the error a shard's try fails with when its own ci/node-health step found the node unhealthy (exit
// status 75: nodeHealthCheck). With AGENT_LOST_MARK, the only two facts that establish a node's fault (nodeFault).
@Field def HEALTH_FAULT_MARK = 'ralphd health-check-failed: '
// The exit status of a shard whose clean pass failed on its own test cases (ci/mutation.py CLEAN_PASS_FAILED_EXIT), and
// where the lane left that pass's junit. The classifier reads that junit, so a failed case is a test failure whatever
// its assertion quotes; a shard that exits with any other status is not given it (a clean pass that failed by the
// node's disk leaves a junit too, and its status is 75).
@Field def CLEAN_PASS_FAILED_STATUS = '3'
@Field def CLEAN_PASS_JUNIT = '.lanes/*/src/mutation/*/clean-junit.xml'
// The reason of a failed try of a block outside twoTries (keptOutBlock) that is neither a lost agent, a refused
// request nor an abort: the block failed on its node, and only a lost agent runs such a block again.
@Field def BLOCK_FAILED_REASON = 'block-failed: the block failed on its node for a reason other than its agent, and is not run again'

// --- labels ----------------------------------------------------------------------------------------

def agentLabel() {
  return (env.RALPHD_CI_AGENT_LABEL ?: '').trim() ?: 'ralphd-dedicated'
}

def extendedLabel() {
  return (env.RALPHD_CI_EXTENDED_AGENT_LABEL ?: '').trim() ?: ((env.RALPHD_CI_DOCKER_AGENT_LABEL ?: '').trim() ?: agentLabel())
}

// The heavy class: its own setting, else the label the extended shards ask for.
def heavyLabel() {
  return (params.HEAVY_LABEL ?: env.RALPHD_CI_HEAVY_LABEL ?: '').trim() ?: extendedLabel()
}

// The mutation class: its own setting, else the heavy label.
def mutationLabel() {
  return (params.MUTATION_LABEL ?: env.RALPHD_CI_MUTATION_LABEL ?: '').trim() ?: heavyLabel()
}

def shardMinutesSetting() {
  return (params.SHARD_MINUTES ?: env.RALPHD_CI_MUTATION_SHARD_MINUTES ?: '').trim() ?: '120'
}

// How many times slower than the node the plan's figures were measured on the slowest node of the class runs a
// shard (ci/mutation.py plan --slowest-node-factor): the planner charges every shard at that rate.
def slowestFactorSetting() {
  return (params.SLOWEST_NODE_FACTOR ?: env.RALPHD_CI_MUTATION_SLOWEST_FACTOR ?: '').trim() ?: '1'
}

// --- nodes -----------------------------------------------------------------------------------------

// The Docker Hub pull login (the pull-only credential, a throwaway DOCKER_CONFIG), as the gate does.
def withDockerAuth(Closure body) {
  def id = (params.DOCKER_CREDENTIALS_ID ?: '').trim()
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
    passOnAgentOrAbort(err)
    echo 'docker hub login unavailable (' + err + '): pulls on this node are anonymous'
  }
  if (!ok) {
    body()
    return
  }
  try {
    withEnv(['DOCKER_CONFIG=' + cfg]) {
      body()
    }
  } finally {
    sh 'rm -rf "' + cfg + '" || true'
  }
}

// node(), on a clean checkout of the commit under test (first: the login script is part of it, and a node
// new to this job has no workspace yet; placed() runs before even that, so a try whose checkout fails still
// names its node and is run again on another one), with the Docker Hub login around the block, and the job workspace
// removed when it ends. Validate runs before the commit is fixed and takes the tip of BRANCH (MUTATION_TIP).
// clean (null: none) runs on the node when the block ends, however it ended (onNode). The build asks for no other
// node until the executor this request held is free again (executorReleased). A block whose agent Jenkins lost
// fails with AGENT_LOST_MARK (judgedAgentLoss).
def authNode(String label, Closure placed, Closure clean, Closure body) {
  try {
    judgedAgentLoss {
      node(label) {
        onNode(placed, body, clean)
      }
    }
  } finally {
    executorReleased()
  }
}

// body (a node block), with Jenkins' own judgement of whether its failure is a lost agent: the retry step's agent()
// condition, which takes the interruption Jenkins sends a block whose node was removed (a FlowInterruptedException
// carrying RemovedNodeCause), an agent gone offline and a closed channel, and nothing else (not an abort, a
// timeout or a failFast). A script cannot read those causes itself in the sandbox (FlowInterruptedException's
// getCauses needs a script approval), and the interruption looks like an abort to it. The step never runs body
// twice: a second pass means the first failed with a lost agent, and the block then fails with AGENT_LOST_MARK
// and the first line of Jenkins' error, which recordFailedTry takes for an `agent-lost` failure of the node
// (an infrastructure failure, run again on another node, and the node excluded). Any other failure goes on
// unchanged.
def judgedAgentLoss(Closure body) {
  def seen = [passes: 0, error: '']
  retry(count: 2, conditions: [agent()]) {
    seen.passes++
    if (seen.passes == 1) {
      try {
        body()
      } catch (err) {
        seen.error = firstErrorLine(err)
        throw err
      }
    }
  }
  if (seen.passes > 1) {
    error(AGENT_LOST_MARK + 'Jenkins lost the agent of the node under the block (' + seen.error + ')')
  }
}

// Whether a failed request's error is judgedAgentLoss's: Jenkins lost the agent of its node.
def agentLost(err) {
  return ('' + err.getMessage()).startsWith(AGENT_LOST_MARK)
}

// A shard's check of its node (ci/node-health heavy, docs/ci.md "Node health") for the disk the plan says the shard
// holds at its peak (NODE_EXTRA_DISK_GB). Its output is kept in .tries, where a failed try's classifier reads it,
// and printed. Exit status 75 is the script's own finding that the node is unhealthy: the try fails with
// HEALTH_FAULT_MARK (healthFailed), which is what keeps the node out of the build. Any other failure of the step
// (a usage error, exit status 2) is an ordinary failed step, and a lost agent or an abort under it goes on as one.
def nodeHealthCheck(String peakDisk) {
  def st = 0
  withEnv(['NODE_EXTRA_DISK_GB=' + peakDisk]) {
    st = sh(returnStatus: true,
            script: 'mkdir -p .tries; st=0; ci/node-health heavy >.tries/node-health.log 2>&1 || st=$?; cat .tries/node-health.log; exit $st')
  }
  if (st == 75) {
    error(HEALTH_FAULT_MARK + 'ci/node-health found this node unhealthy (script returned exit code 75)')
  }
  if (st != 0) {
    error('ci/node-health could not check the node: script returned exit code ' + st)
  }
}

// Whether a failed try's error is nodeHealthCheck's: the shard's own ci/node-health step found its node unhealthy.
def healthFailed(err) {
  return ('' + err.getMessage()).startsWith(HEALTH_FAULT_MARK)
}

// Whether a failed try establishes that its node is at fault: Jenkins' own agent() condition took the failure for a
// lost agent (agentLost), or the shard's own ci/node-health step found the node unhealthy (healthFailed). Nothing
// else does, whatever words the failure's text or the classifier's reason carry.
def nodeFault(err) {
  return agentLost(err) || healthFailed(err)
}

// The block on its node: placed(), the workspace reclaimed, the checkout, body with the Docker Hub login. Then,
// however any of them ended (passed, failed, timed out, aborted, the checkout itself included), clean (a shard's
// cleanShard: after the body's last step, so after a shard's stash and after a failed try's classifier read the
// log), and last the job workspace's removal.
def onNode(Closure placed, Closure body, Closure clean) {
  try {
    placed()
    reclaimWorkspace()
    checkoutNode()
    withDockerAuth(body)
  } finally {
    try {
      if (clean != null) {
        clean.call()
      }
    } finally {
      cleanJobWorkspace()
    }
  }
}

// How long the build waits, after a node block has ended, before it may ask for that node again. Jenkins frees
// the executor a node block held on its timer pool (ExecutorStepExecution.finish submits the executable's
// completion there as the block ends), which can be after the block's step has returned, so a request made at once could be
// given the same node's other executor while the first is still held: the build would hold two executors of one
// node. The sleep below is scheduled on that same timer pool after the completion was submitted, so the
// completion runs first, and the seconds are its margin.
@Field def RELEASE_FENCE_SECONDS = 15

// After a node request of the build has ended (its block returned or failed, or the request was withdrawn): the
// fence before the build may ask for that node again. A shard's node stays claimed (shardNodes) through it.
def executorReleased() {
  sleep(time: RELEASE_FENCE_SECONDS, unit: 'SECONDS')
}

// --- one shard per node -----------------------------------------------------------------------------

// The nodes that run a shard of this build right now, and how many times that list has changed. Each shard
// sizes its children for a whole node (ci/mutation.py shard), so two shards on one node would run twice the
// load the plan sized: a node holds at most one shard of the build at a time, whatever its executor count.
// The branches of a parallel step share one program thread, so a check of the list and the claim that follows
// it, with no step between them, cannot interleave with another branch. A node stays claimed until the executor
// its shard held is free again (executorReleased), so no request of the build is given that node's other executor.
@Field def shardNodes = []
@Field def shardNodeChanges = 0
// The shard requests of this build waiting for their turn to ask, first in line first. Only the first has a
// request in the Jenkins queue, so no two requests of the build are ever placed on one node, and the build
// never holds a second executor of a node: the next asks once the first has claimed its node (and excludes
// it), or once a withdrawn or left request's executor is free again (executorReleased). A withdrawn request goes to the back of the line, so a retry that may not
// take the node just released lets a shard that may take it ask first.
@Field def shardAskers = []
@Field def shardAskTickets = 0

// The label a shard asks for: the class's label minus the nodes the build keeps out (keepOut: excludedNodes) and
// every node already running a shard of this build.
def freeShardLabel(String label, boolean keepOut) {
  def ask = label
  def kept = keepOut ? excludedNodeNames() : []
  for (int i = 0; i < kept.size(); i++) {
    ask = '(' + ask + ') && !' + quotedLabelAtom(kept[i])
  }
  for (int i = 0; i < shardNodes.size(); i++) {
    ask = '(' + ask + ') && !' + quotedLabelAtom(shardNodes[i])
  }
  return ask
}

// authNode for a shard: on a node of `label` that runs no other shard of this build, its name returned. The
// request names no node of the class, only those busy with this build's shards, so it can land on any free one.
// It waits for its turn to ask (shardAskers), then in the queue, holding no executor either way, while every
// node of the label runs one: each time a shard of the build releases its node, the queued request is withdrawn
// (a watcher branch beside it, with failFast) and asks again, at the back of the line, without that node. The
// node a request is given is claimed before any other step, so the next shard's request already excludes it, and
// stays claimed after the block until its executor is free again (executorReleased). clean: as authNode's, and a
// block whose agent Jenkins lost fails with AGENT_LOST_MARK as authNode's does (judgedAgentLoss).
// limitMinutes (0: none) bounds how long the request may wait in the queue without being placed, counting only
// the time it excluded no node of this build: a wait for the build's own shards is not a missing node. On that
// bound it returns '' and runs nothing. keepOut: the request also excludes the nodes the build keeps out
// (excludedNodes, read each time it asks, so a node excluded while it waits is left out of its next ask, and a
// node it is given that was excluded since is left at once); when it asks that way with no bound of its own it is
// bounded at RETRY_AGENT_MINUTES, so the caller can ask for the plain label once the exclusions left nothing
// placed in that time, and a build never waits on a label its own exclusions emptied.
def shardNode(String label, Closure placed, Closure body, Closure clean, int limitMinutes, boolean keepOut) {
  def waited = 0L
  while (true) {
    shardAskTickets++
    def ticket = shardAskTickets
    shardAskers = shardAskers + [ticket]
    def claim = [node: '', left: false, replan: false, expired: false]
    def counts = false
    def started = 0L
    def ask = ''
    try {
      waitUntil(initialRecurrencePeriod: 1000, quiet: true) {
        shardAskers[0] == ticket
      }
      def seen = shardNodeChanges
      ask = freeShardLabel(label, keepOut)
      def limit = limitMinutes
      if (keepOut && limit <= 0 && excludedNodes) {
        limit = RETRY_AGENT_MINUTES
      }
      counts = shardNodes.isEmpty()
      started = System.currentTimeMillis()
      parallel(failFast: true, place: {
        judgedAgentLoss {
          node(ask) {
            if (claim.replan || claim.expired || shardNodes.contains(env.NODE_NAME) ||
                (keepOut && excludedNodeNames().contains(env.NODE_NAME))) {
              claim.left = true
              return
            }
            claim.node = env.NODE_NAME
            shardNodes = shardNodes + [claim.node]
            shardNodeChanges++
            shardAskers = shardAskers - [ticket]
            onNode(placed, body, clean)
          }
        }
      }, watch: {
        waitUntil(initialRecurrencePeriod: 1000, quiet: true) {
          claim.node || claim.left || shardNodeChanges != seen ||
            (limit > 0 && counts && waited + System.currentTimeMillis() - started > limit * 60000L)
        }
        if (!claim.node && !claim.left) {
          if (shardNodeChanges != seen) {
            claim.replan = true
          } else {
            claim.expired = true
          }
          error('ralphd placement: the request for ' + ask + ' is withdrawn')
        }
      })
    } catch (err) {
      if (claim.node || !(claim.replan || claim.expired)) {
        throw err
      }
    } finally {
      // the request is over: its node, if it was given one, is released only once the executor is free again
      if (ask) {
        executorReleased()
      }
      if (claim.node) {
        shardNodes = shardNodes - [claim.node]
        shardNodeChanges++
      }
      shardAskers = shardAskers - [ticket]
    }
    if (claim.node) {
      return claim.node
    }
    if (counts) {
      waited += System.currentTimeMillis() - started
    }
    if (claim.expired) {
      return ''
    }
    echo 'ralphd placement: ' + (claim.left ? 'the node it was given runs another shard of this build or is excluded from it' :
                                 'a node of this build was released or excluded') + '; asking again'
  }
}

// The node a block runs on: a shard's (o.exclusive) holds no other shard of the build and none the build keeps
// out (shardNode, the plain label only once the exclusions left nothing placed within RETRY_AGENT_MINUTES); any
// other block's, none the build keeps out either (keptOutNode, with the same fallback).
def placeNode(Map o, String label, Closure placed, Closure body) {
  if (o.exclusive) {
    if (!shardNode(label, placed, body, o.clean, 0, true)) {
      echo 'ralphd placement: ' + o.name + ': no node of ' + label + ' outside the excluded nodes was placed within ' +
           RETRY_AGENT_MINUTES + ' minutes; asking for the plain label'
      shardNode(label, placed, body, o.clean, 0, false)
    }
  } else {
    keptOutNode(label, [], placed, o.clean, body)
  }
}

// authNode for a node block that is not a shard's (Validate, Prepare's first try, Merge, the post step's record):
// on a node of `label` outside the nodes the build keeps out (excludedNodes, read when it asks). With none
// excluded it asks for the label itself. Else it asks for the label without them, and when that request was not
// placed within RETRY_AGENT_MINUTES (withdrawn: nodeWithin), for the plain label once, so a build never waits on a
// label its own exclusions emptied. avoid: nodes this request alone keeps out as well (the record published again
// keeps out the nodes the record failed on), which joins no node to the build's exclusions.
def keptOutNode(String label, List avoid, Closure placed, Closure clean, Closure body) {
  def kept = excludedNodeNames()
  for (int i = 0; i < avoid.size(); i++) {
    if (avoid[i] && !kept.contains(avoid[i])) {
      kept << avoid[i]
    }
  }
  if (kept) {
    def ask = labelWithout(label, kept)
    if (nodeWithin(ask, RETRY_AGENT_MINUTES, placed, clean, body)) {
      return
    }
    echo 'ralphd placement: no node of ' + ask + ' was placed within ' + RETRY_AGENT_MINUTES +
         ' minutes; asking for the plain label ' + label
  }
  authNode(label, placed, clean, body)
}

// A node block of agentLabel() that is no twoTries block (Validate, Merge, the post step's record), on a node
// outside the build's exclusions (keptOutNode). A try whose agent Jenkins lost (judgedAgentLoss), in whichever of
// them, is a failed try like a shard's: on the record (recordFailedTry: infrastructure, `agent-lost`, with its
// stage and try), its node excluded from every later request of the build, and the block runs once more on a
// node outside the exclusions (the plain label only after RETRY_AGENT_MINUTES), named in the first try's line
// when it passes there. A second lost agent is recorded too and fails the block. Any other failure of either try
// (a failed step, a refused request, an abort or a bound that ran out) is recorded as well, with its node, its try,
// its class (`failed`, `refused` or `aborted`) and reason, and excludes no node; it is not run again, and its error
// goes on unchanged. body runs from the start on each try. The second try names its node in the first try's line
// as soon as it holds it (so the record's own file, written in that try, has it) and takes it back if it fails. avoid: nodes the block's requests keep out as well, as
// keptOutNode's (none but for the record published again).
def keptOutBlock(String name, List avoid, Closure body) {
  def first = null
  for (int attempt = 1; attempt <= 2; attempt++) {
    def held = [node: '', entry: null]
    try {
      recordedTry([name: name], attempt, held, [cls: 'failed', reason: BLOCK_FAILED_REASON, node: ''], {
        // a failed second try takes its node back out of the first try's line before it is recorded
        if (first != null) {
          first.retry = ''
        }
      }) {
        keptOutNode(agentLabel(), avoid, {
          held.node = env.NODE_NAME
          if (first != null) {
            first.retry = held.node
          }
        }, null, body)
      }
      if (first != null) {
        retriedStages << [stage: name, failed: first.node, node: held.node, error: first.cls + ': ' + first.reason]
        echo 'ralphd retry: ' + name + ' passed on its second try on ' + held.node + ' after losing its agent on ' + first.node
      }
      return
    } catch (err) {
      // recordedTry put the failed try on the record before its error came here; only a lost agent runs the block again.
      if (!agentLost(err) || attempt == 2) {
        throw err
      }
      first = held.entry
      echo 'ralphd retry: ' + name + ' lost its agent on ' + (held.node ?: 'no node') + ' (' + first.reason + '); running it once more without that node'
    }
  }
}

// authNode(ask, ...), its request withdrawn when no node was placed for it within `minutes` (a watcher branch
// beside it, with failFast, as shardNode's): the node it ran on, or '' when it was withdrawn and ran nothing. A
// node given to it after it was withdrawn is left at once, before placed().
def nodeWithin(String ask, int minutes, Closure placed, Closure clean, Closure body) {
  def claim = [node: '', expired: false]
  def started = System.currentTimeMillis()
  try {
    parallel(failFast: true, place: {
      authNode(ask, {
        if (claim.expired) {
          error('ralphd placement: the request for ' + ask + ' was given a node after it was withdrawn')
        }
        claim.node = env.NODE_NAME
        placed.call()
      }, clean, body)
    }, watch: {
      waitUntil(initialRecurrencePeriod: 1000, quiet: true) {
        claim.node || System.currentTimeMillis() - started > minutes * 60000L
      }
      if (!claim.node) {
        claim.expired = true
        error('ralphd placement: the request for ' + ask + ' is withdrawn')
      }
    })
  } catch (err) {
    if (claim.node || !claim.expired) {
      throw err
    }
  }
  return claim.node
}

// A workspace an earlier build left behind that Jenkins' own clean before a fresh clone cannot empty (a
// directory a test made unreadable): handed back and made owner-accessible first, as ci/jenkins-reap.sh does
// after the checkout, in a root container of the pinned image. An empty workspace (a node new to this job)
// needs nothing and pulls nothing. Never fails the build.
def reclaimWorkspace() {
  sh 'if [ -n "$(ls -A)" ]; then docker run --rm --user 0:0 -v "$PWD:/reap" "$PY_IMAGE" sh -c \'chown -R "$0:$1" /reap && chmod -R u+rwX /reap\' "$(id -u)" "$(id -g)" || true; fi'
}

// Removes this node's job workspace and its @tmp sibling. Containers write into the workspace as root or the
// lane uid, so ci/jenkins-reap.sh hands it back first. It runs with the container labels cleared, so it removes
// no container: each lane's containers are removed by the lane's own labels (mutationLane's finally, and a
// shard's cleanShard), and a lane container an earlier build of this job left on the node by cleanShard
// (ci/jenkins-shard-clean.sh). An error of its own never fails the build (the build goes on); a lost agent does
// (whatever Jenkins' agent() condition takes for one: lostAgentIn), which fails the block it ends
// (judgedAgentLoss) and is not a cleanup error, and so does an abort or a timeout (passOnAgentOrAbort).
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
    passOnAgentOrAbort(err)
    echo 'workspace cleanup on ' + env.NODE_NAME + ' did not finish (' + err + '); the build goes on'
  }
}

// A node name as a label expression atom: quoted, with `\` and `"` escaped.
def quotedLabelAtom(String name) {
  return '"' + name.replace('\\', '\\\\').replace('"', '\\"') + '"'
}

def otherAgentLabel(String label, String failedNode) {
  return failedNode ? '(' + label + ') && !' + quotedLabelAtom(failedNode) : label
}

// The label without each of the given nodes.
def labelWithout(String label, List nodes) {
  def ask = label
  for (int i = 0; i < nodes.size(); i++) {
    ask = '(' + ask + ') && !' + quotedLabelAtom(nodes[i])
  }
  return ask
}

// Whether Jenkins' own retry condition agent(), the one judgedAgentLoss asks, takes the throwable t for a lost
// agent: the interruption of a block whose node was removed, an agent gone offline (AgentOfflineException), a
// closed channel (ChannelClosedException, ClosedChannelException, an EOFException) or a node context the block no
// longer has (a missing FilePath, Computer, Node...). The condition is asked, never copied: the retry step runs a
// closure that throws t once, and it runs that closure a second time (which then does nothing) only when the
// condition took t.
def agentTakes(t) {
  def seen = [passes: 0]
  try {
    retry(count: 2, conditions: [agent()]) {
      seen.passes++
      if (seen.passes == 1) {
        throw t
      }
    }
  } catch (ignored) {
    return false
  }
  return seen.passes > 1
}

// The lost agent in a failure: the failure itself or the first of its causes that agent() takes (agentTakes),
// null when there is none. The cleanups hand that one on, so judgedAgentLoss, which asks the same condition of
// the failure the node block ends with, takes it whatever the condition does with the exception that wraps it.
def lostAgentIn(err) {
  def cause = err
  for (int depth = 0; cause != null && depth < 8; depth++) {
    if (agentTakes(cause)) {
      return cause
    }
    cause = cause.getCause()
  }
  return null
}

// What a helper of a node block that logs its own errors and lets the build go on (cleanJobWorkspace,
// cleanShard, the Docker Hub login, the dependency-cache health check) still hands on, by throwing it: a lost
// agent (lostAgentIn), which is the failure of the block (judgedAgentLoss: recorded, its node excluded, the block
// run again), and an abort or a timeout of the helper itself. It returns when err is the helper's own error.
def passOnAgentOrAbort(err) {
  def lost = lostAgentIn(err)
  if (lost != null) {
    throw lost  // the agent is gone, not the helper's error: judgedAgentLoss takes it from here
  }
  if (err.getClass().getSimpleName() == 'FlowInterruptedException') {
    throw err  // an abort or a timeout, not the helper's error
  }
}

def firstErrorLine(err) {
  def s = ('' + err).trim()
  def nl = s.indexOf('\n')
  if (nl >= 0) {
    s = s.substring(0, nl)
  }
  return s.size() > 200 ? s.substring(0, 200) + '...' : s
}

// An abort or a timeout is not a failure of the block, and a request the tools refuse (exit status 2 of
// ci/mutation.py) fails the same way on every node: neither is run again.
def runsAgain(err) {
  if (err.getClass().getSimpleName() == 'FlowInterruptedException') {
    return false
  }
  return !(('' + err.getMessage()).endsWith('exit code 2'))
}

// Runs body(label) in a node, at most twice: the first try asks for the block's own label (a shard's without the
// nodes the build keeps out); a failure of it (a failed script, its bound, a lost agent) is classified on its node
// (classifyFailure) and, unless it is a test failure, runs once more on another agent of the label,
// `(<label>) && !"<failed node>"` and `&& !"<node>"` for each node the build excluded, waiting at most
// RETRY_AGENT_MINUTES for one on top of the block's bound, then the plain label, then fails. A block that
// passes only on its second try is listed (retriedStages), with the failed node and the reason. Every failed
// try is recorded (recordedTry, recordFailedTry: failedTries) with its class and reason, run again or not, and a node that
// failed its health check or lost its agent joins the build's exclusion list (excludeNode).
// o.name: the name the record and messages use. o.label: { int attempt -> label }. o.minutes: the body's bound.
// o.exclusive: a shard, placed by shardNode on a node that runs no other shard of the build (both tries).
// o.clean: run on the node after each try, however it ended, its checkout included (onNode).
def twoTries(Map o, Closure body) {
  def failedNode = ''
  def firstError = ''
  def failure = [cls: '', reason: '', node: '']
  def first = null
  def label = o.label.call(1)
  def held1 = [node: '', entry: null]
  try {
    recordedTry(o, 1, held1, failure, null) {
      placeNode(o, label, { held1.node = env.NODE_NAME }) {
        classifiedTry(o, label, body, failure)
      }
    }
    return
  } catch (err) {
    // recordedTry put the failed try on the record before its error came here
    failedNode = held1.node
    first = held1.entry
    if (!runsAgain(err)) {
      throw err
    }
    firstError = (failure.cls ? failure.cls + ': ' + failure.reason + '; ' : '') + firstErrorLine(err)
    if (failure.cls == 'test') {
      echo 'ralphd retry: ' + o.name + ' is not run again: its failure on ' + failedNode + ' is a test failure (' + firstError + ')'
      throw err
    }
    echo 'ralphd retry: ' + o.name + ' failed on ' + (failedNode ?: 'no node') + ' (' + firstError + ')'
  }
  if (!failedNode) {
    error(o.name + ': its first try got no node of ' + label + ', so no second try (' + firstError + ')')
  }
  def held = [node: '', entry: null]
  def second = [cls: '', reason: '', node: '']
  def passedOn = recordedTry(o, 2, held, second, null) {
    onOtherAgent(o, o.label.call(2), failedNode, body, held, second)
  }
  first.retry = passedOn
  retriedStages << [stage: o.name, failed: failedNode, node: passedOn, error: firstError]
  echo 'ralphd retry: ' + o.name + ' passed on its second try on ' + passedOn + ' after failing on ' +
       failedNode + ' (' + firstError + ')'
}

// The names of the nodes the build keeps out of its node requests (a copy, built by index).
def excludedNodeNames() {
  def names = []
  for (int i = 0; i < excludedNodes.size(); i++) {
    names << excludedNodes[i].node
  }
  return names
}

// The reason prefixes that name a node's fault. A failed try carries one only when nodeFault established it
// (recordFailedTry): any other reason that starts with one (a classifier's reading of the text) is recorded as
// UNCONFIRMED_FAULT instead, with the classifier's words after it.
@Field def NODE_FAULT_CASES = ['agent-lost:', 'health-check-failed:']
@Field def UNCONFIRMED_FAULT = 'unconfirmed-node-fault: neither Jenkins nor ci/node-health found the node at fault; the classifier read '

// Puts the node of a failed try on the build's exclusion list when the try established its node's fault (fault:
// nodeFault), once per node (the first reason stays), and tells the requests waiting in the queue to ask again
// without it (shardNodeChanges). True when the node is on the list afterwards. A try that failed for any other
// reason (a classifier that could not be launched, a registry that answered 503, a full disk, a memory stall, an
// error whose text names a contact or a node) is run again on another node, and its node stays in the build's
// later requests.
def excludeNode(String node, String stage, String reason, boolean fault) {
  if (!node || !fault) {
    return false
  }
  if (!excludedNodeNames().contains(node)) {
    excludedNodes << [node: node, stage: stage, reason: reason]
    shardNodeChanges++
    echo 'ralphd: node ' + node + ' is excluded from the rest of the build (' + stage + ': ' + reason + ')'
  }
  return true
}

// The one way a try of a node block runs (twoTries' two tries of Prepare and the shards, keptOutBlock's of
// Validate, Merge and the post step's record and record-again): request (the node request and the block on it,
// its cleanups included) is the try, and whatever it fails with, wherever on the node or in the request, is put on
// the record (recordFailedTry: its node, try, class and reason, and the node excluded from the rest of the build
// when the reason names it) before the error goes on, unchanged. A helper on the node that logs its own errors
// (cleanJobWorkspace, cleanShard, the Docker Hub login, the dependency-cache health check) hands a lost agent on
// (passOnAgentOrAbort), so it ends the try here too. held.node: the node the try holds, named by its placed() as
// soon as it holds one; held.entry: the try's line once it failed. beforeRecord (null: none) runs first.
// failure: the class and reason the try's classifier gave (classifiedTry), if it ran.
def recordedTry(Map o, int attempt, Map held, Map failure, Closure beforeRecord, Closure request) {
  try {
    return request.call()
  } catch (err) {
    if (beforeRecord != null) {
      beforeRecord.call()
    }
    held.entry = recordFailedTry(o, attempt, held.node, failure, err)
    throw err
  }
}

// One failed try on the record (failedTries), with its class and reason: the classifier's, `agent-lost`
// (infrastructure, run again) for a try whose agent Jenkins lost (judgedAgentLoss: a node removed under it is
// interrupted, which would otherwise look like an abort), `refused` for a request the tools refused (exit status 2)
// and `aborted` for an abort or a bound that ran out, neither of which is run again, and, for a try that failed
// outside its body (on its node, or asking for one: a checkout the upstream refused, a placement), which was never
// classified and whose agent Jenkins did not judge lost, `node-request-failed` (infrastructure, run again): a
// failure whose node is not shown to be at fault, so it does not keep that node out of the build's later requests.
// The entry is returned: a second try that passes sets its retry. Only a try that established its node's fault
// (nodeFault: Jenkins lost the agent, or the shard's ci/node-health step found the node unhealthy) is recorded as
// `agent-lost` or `health-check-failed` and joins its node to the exclusion list (excludeNode); a classifier that
// could not run keeps its own class and reason (`classifier-unavailable`, infrastructure, run again), and a
// classifier's reason that names a node's fault the try did not establish is recorded as UNCONFIRMED_FAULT
// (infrastructure, run again): neither excludes anything.
def recordFailedTry(Map o, int attempt, String node, Map failure, err) {
  if (agentLost(err)) {
    failure.cls = 'infrastructure'
    failure.reason = 'agent-lost: ' + ('' + err.getMessage()).substring(AGENT_LOST_MARK.length())
  } else if (healthFailed(err)) {
    failure.cls = 'infrastructure'
    failure.reason = 'health-check-failed: ' + (failure.reason.startsWith('health-check-failed: ') ?
                     failure.reason.substring('health-check-failed: '.length()) :
                     ('' + err.getMessage()).substring(HEALTH_FAULT_MARK.length()))
  } else if (err.getClass().getSimpleName() == 'FlowInterruptedException') {
    failure.cls = 'aborted'
    failure.reason = 'aborted-or-bound: the build was aborted or the try ran past its bound, and is not run again'
  } else if (!runsAgain(err)) {
    failure.cls = 'refused'
    failure.reason = 'request-refused: the tools refused the request (exit status 2), which fails the same way on every node'
  } else if (!failure.cls) {
    failure.cls = 'infrastructure'
    failure.reason = 'node-request-failed: the try failed outside its body, on its node or asking for one'
  }
  if (!nodeFault(err) && namesNodeFault(failure.reason)) {
    failure.reason = UNCONFIRMED_FAULT + failure.reason
  }
  def entry = [stage: o.name, attempt: attempt, node: failure.node ?: node, retry: '', error: firstErrorLine(err),
               cls: failure.cls, reason: failure.reason]
  entry.excluded = excludeNode(entry.node, o.name, failure.reason, nodeFault(err))
  failedTries << entry
  return entry
}

// Whether a reason starts with a case that names a node's fault (NODE_FAULT_CASES).
def namesNodeFault(String reason) {
  for (int i = 0; i < NODE_FAULT_CASES.size(); i++) {
    if (reason.startsWith(NODE_FAULT_CASES[i])) {
      return true
    }
  }
  return false
}

// body(label) on the node this try holds. A failure of the first try (`failure` given) is classified here, on the
// node, while its workspace still holds the lane's log (ci/jenkins-lane.sh keeps it in .tries): the class and
// reason go to `failure`, and the failure goes on unchanged. o.clean runs after it, in onNode's finally.
def classifiedTry(Map o, String label, Closure body, Map failure) {
  try {
    body(label)
  } catch (err) {
    if (failure != null && err.getClass().getSimpleName() != 'FlowInterruptedException') {
      failure.node = env.NODE_NAME
      def found = classifyFailure(err)
      failure.cls = found.cls
      failure.reason = found.reason
    }
    throw err
  }
}

// [cls:, reason:] of the failed try that just ended on this node, from ci/failure_class.py (in a throwaway
// container of PY_IMAGE, as the other tool steps run): the step's exit status, the log the lane kept and Jenkins'
// own error text. It is told that the pipeline judges its node's faults here (--node-judged): no error text makes a try
// `agent-lost`, which only judgedAgentLoss establishes (recordFailedTry). A classifier that cannot run after a failure makes the try infrastructure (run again), but it
// does not show the node at fault (the launch can fail upstream, at a registry), so it excludes nothing. The classifier is
// not the try's body: a lost agent under it is the lost agent of the block (passOnAgentOrAbort hands it on, so it is
// recorded as `agent-lost`), and an abort or a bound that ran out under it is the abort of the try, which is recorded
// as `aborted` and is never taken for a classifier that could not run, which would run the try again.
def classifyFailure(err) {
  try {
    def text = '' + err
    writeFile file: '.tries/error.txt', text: text
    def args = ''
    def status = exitStatusOf(text)
    if (status) {
      args += ' --status ' + status
    }
    if (status == CLEAN_PASS_FAILED_STATUS) {
      args += ' --junit "' + CLEAN_PASS_JUNIT + '"'
    }
    def out = sh(returnStdout: true,
                 script: 'ci/jenkins-step.sh failure-class "$PY_IMAGE" -- python ci/failure_class.py' + args +
                         ' --node-judged --error-file .tries/error.txt --log ".tries/*.log"').trim()
    def line = out.substring(out.lastIndexOf('\n') + 1)
    def tab = line.indexOf('\t')
    def cls = tab > 0 ? line.substring(0, tab) : ''
    if (cls == 'infrastructure' || cls == 'test') {
      return [cls: cls, reason: line.substring(tab + 1)]
    }
    return [cls: 'infrastructure', reason: 'classifier-unavailable: it printed no class (' + firstErrorLine(out) + ')']
  } catch (classifyErr) {
    passOnAgentOrAbort(classifyErr)
    return [cls: 'infrastructure', reason: 'classifier-unavailable: the node could not run it (' + firstErrorLine(classifyErr) + ')']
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

// The second try: asks for the label without the node the first try failed on and the nodes the build excluded,
// then the plain label. held.node names the node the try was placed on as soon as it is, and `failure` gets its
// class and reason when it fails there (classifiedTry), so the record of a failed second try names both.
def onOtherAgent(Map o, String label, String failedNode, Closure body, Map held, Map failure) {
  def bound = RETRY_AGENT_MINUTES + o.minutes
  def asks = [otherAgentLabel(label, failedNode)]
  if (asks[0] != label) {
    asks << label
  }
  for (int i = 0; i < asks.size(); i++) {
    def placedOn = ''
    def started = System.currentTimeMillis()
    def keepOut = asks[i] != label
    if (o.exclusive) {
      // A shard: its body has its own bound, and the placement bound counts no wait for the build's own shards.
      echo 'ralphd retry: ' + o.name + ' asks for ' + asks[i] + ' (placement bound ' + bound + ' minutes)'
      placedOn = shardNode(asks[i], { held.node = env.NODE_NAME }, { classifiedTry(o, label, body, failure) }, o.clean, bound, keepOut)
      if (placedOn) {
        return placedOn
      }
      echo 'ralphd retry: no node of ' + asks[i] + ' was placed within ' + bound + ' minutes'
      continue
    }
    try {
      def ask = keepOut ? labelWithout(asks[i], excludedNodeNames()) : asks[i]
      echo 'ralphd retry: ' + o.name + ' asks for ' + ask + ' (bound ' + bound + ' minutes)'
      timeout(time: bound, unit: 'MINUTES') {
        authNode(ask, { placedOn = env.NODE_NAME; held.node = placedOn }, o.clean) {
          classifiedTry(o, label, body, failure)
        }
      }
      return placedOn
    } catch (err) {
      // A try that ran on a node failed there; an abort comes before the bound. Only the bound running out
      // while no node was placed moves on to the next label.
      if (placedOn || System.currentTimeMillis() - started < bound * 60000L - 5000L) {
        throw err
      }
      echo 'ralphd retry: no node of ' + asks[i] + ' was placed within ' + bound + ' minutes'
    }
  }
  error(o.name + ': its second try found no node of ' + asks.join(' nor ') + ' within ' + bound + ' minutes each')
}

// --- the dependency cache and the wheelhouse ----------------------------------------------------------

// This build's one decision about the site's dependency cache (ci/jenkins-deps-cache.sh), taken on its first
// node from the site's RALPHD_CI_* variables: the cache is used only when it answered its health request (or
// has none). Sets CI_DEPS_PIP_INDEX_URL and CI_DEPS_NPM_REGISTRY; empty means the public index.
def decideDepsCache() {
  if (env.CI_DEPS_DECIDED == 'true') {
    return
  }
  def chosen = [CI_DEPS_PIP_INDEX_URL: '', CI_DEPS_NPM_REGISTRY: '']
  withEnv(['DEPS_PIP_INDEX_URL=' + (env.RALPHD_CI_PIP_INDEX_URL ?: '').trim(),
           'DEPS_NPM_REGISTRY=' + (env.RALPHD_CI_NPM_REGISTRY ?: '').trim(),
           'DEPS_HEALTH_URL=' + (env.RALPHD_CI_DEPS_HEALTH_URL ?: '').trim()]) {
    try {
      def lines = sh(returnStdout: true, script: 'ci/jenkins-deps-cache.sh').trim().split('\n')
      for (int i = 0; i < lines.size(); i++) {
        def at = lines[i].indexOf('=')
        if (at > 0 && chosen.containsKey(lines[i].substring(0, at).trim())) {
          chosen[lines[i].substring(0, at).trim()] = lines[i].substring(at + 1).trim()
        }
      }
    } catch (err) {
      passOnAgentOrAbort(err)
      echo 'dependency cache: the health check could not run (' + err + '); this build uses the public package indexes'
    }
  }
  env.CI_DEPS_PIP_INDEX_URL = chosen.CI_DEPS_PIP_INDEX_URL
  env.CI_DEPS_NPM_REGISTRY = chosen.CI_DEPS_NPM_REGISTRY
  env.CI_DEPS_DECIDED = 'true'
}

// Validate resolves MUTATION_SHA (SHA, else the tip of BRANCH); every later node checks out exactly that commit.
def checkoutNode() {
  if (env.MUTATION_SHA) {
    checkout([$class: 'GitSCM', branches: [[name: env.MUTATION_SHA]], userRemoteConfigs: scm.userRemoteConfigs])
  } else {
    env.MUTATION_TIP = checkout(scm).GIT_COMMIT
  }
  sh 'ci/jenkins-reap.sh'
  sh 'git clean -ffdxq'
}

// This node's wheelhouse for the checkout's dependency lock (built here, offline afterwards): its path.
def wheelhouse() {
  env.WHEELHOUSE_LOCK = sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh lock').trim()
  decideDepsCache()
  sh 'ci/jenkins-wheelhouse.sh build'
  return sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh locate').trim()
}

// --- the stages' work ----------------------------------------------------------------------------------

// The build's parameters as the tools read them, in the environment of one `sh`.
def parameterEnv() {
  return ['AREAS=' + (params.AREAS ?: '').trim(), 'MODE=' + (params.MODE ?: '').trim(),
          'SEED=' + (params.SEED ?: '').trim(), 'BASE=' + (params.BASE ?: '').trim(),
          'BEFORE=' + (params.BEFORE ?: '').trim(), 'SHA=' + (params.SHA ?: '').trim(),
          'SHARD_MINUTES=' + shardMinutesSetting(), 'SLOWEST_NODE_FACTOR=' + slowestFactorSetting()]
}

// Validate: the parameters, resolved. Fails the build, naming the parameter, before any heavy node is asked for.
// A Validate whose agent Jenkins lost is recorded, its node excluded, and runs again on another node (keptOutBlock).
def validateParameters() {
  keptOutBlock('Validate', []) {
    timeout(time: SMALL_STEP_MINUTES, unit: 'MINUTES') {
      def resolved = [:]
      withEnv(parameterEnv()) {
        def lines = sh(returnStdout: true, script: 'ci/jenkins-step.sh mutation-validate "$PY_IMAGE" ' +
                       '-e AREAS -e MODE -e SEED -e BASE -e BEFORE -e SHA -e SHARD_MINUTES -e SLOWEST_NODE_FACTOR -- ' +
                       'python3 ci/mutation.py validate').trim().split('\n')
        for (int i = 0; i < lines.size(); i++) {
          def at = lines[i].indexOf('=')
          if (at > 0) {
            resolved[lines[i].substring(0, at).trim()] = lines[i].substring(at + 1).trim()
          }
        }
      }
      env.MUTATION_AREAS = resolved.areas ?: ''
      env.MUTATION_MODE = resolved.mode ?: ''
      env.MUTATION_SHARD_MINUTES = resolved.shard_minutes ?: ''
      env.MUTATION_SLOWEST_NODE_FACTOR = resolved.slowest_node_factor ?: ''
      env.MUTATION_SHA = (params.SHA ?: '').trim() ?: env.MUTATION_TIP
      if ((params.BEFORE ?: '').trim()) {
        env.MUTATION_BEFORE_RECORDED = recordedBeforeSha()
      }
      currentBuild.description = env.MUTATION_AREAS + ' ' + env.MUTATION_MODE +
          (env.MUTATION_MODE == 'sample' ? ' seed ' + (params.SEED ?: '').trim() : ' since ' + (params.BASE ?: '').trim()) +
          ' @ ' + env.MUTATION_SHA.take(9) + ((params.BEFORE ?: '').trim() ? ' before #' + (params.BEFORE ?: '').trim() : '')
    }
  }
}

// One lane container (ci/jenkins-lane.sh) running ci/jenkins-mutation.sh <step> in the lane's own checkout.
def mutationLane(String lane, int minutes, String extraOptions, String step) {
  withEnv(['MUTATION_SEED=' + (params.SEED ?: '').trim(), 'MUTATION_BASE=' + (env.MUTATION_BASE_SHA ?: ''),
           'MUTATION_BEFORE_SHA=' + (env.MUTATION_BEFORE_SHA ?: ''),
           'BUILD_TAG=' + env.BUILD_TAG + '-' + lane, 'RALPHD_RUN_ID=' + env.BUILD_TAG.toLowerCase().replaceAll('[^a-z0-9_.-]', '-') + '-' + lane,
           'GIT_COMMIT=' + env.MUTATION_SHA]) {
    try {
      sh 'ci/jenkins-lane.sh ' + lane + ' ' + minutes + ' "$PY_IMAGE" --pids-limit=4096 ' + extraOptions +
         ' -e MUTATION_AREAS -e MUTATION_MODE -e MUTATION_SEED -e MUTATION_BASE -e MUTATION_BEFORE_SHA -e MUTATION_BEFORE_DIR -e MUTATION_SHARD_MINUTES -e MUTATION_SLOWEST_NODE_FACTOR -e MUTATION_INPUT' +
         ' -- ci/jenkins-mutation.sh ' + step
    } finally {
      // The lane's container and its docker tier's, by the lane's own labels, however the lane ended. An abort
      // that Jenkins has to force (the step terminated before ci/jenkins-lane.sh's own trap removed the
      // container) leaves it running otherwise: cleanJobWorkspace reaps with the labels cleared.
      sh '[ ! -x ci/jenkins-reap.sh ] || ci/jenkins-reap.sh || true'
    }
  }
}

// Prepare: the plan's shard lines, from the lane's result, as Maps (an id, an area and numbers only).
def readPlanLines(String text) {
  def shards = []
  def lines = text.trim() ? text.trim().split('\n') as List : []
  for (int i = 0; i < lines.size(); i++) {
    def f = lines[i].trim().split('\t') as List
    if (f.size() != 6 || !(f[0] ==~ /[a-z0-9][a-z0-9-]*/) || !(f[1] ==~ /[a-z][a-z0-9_]*/) ||
        !(f[2] ==~ /[0-9]+/) || !(f[3] ==~ /[0-9]+/) || !(f[4] ==~ /[0-9.e+]+/) || !(f[5] ==~ /[0-9.e+]+/)) {
      error('the mutation plan printed a line that is not a shard: ' + lines[i])
    }
    shards << [id: f[0], area: f[1], start: f[2], count: f[3], seconds: f[4], peakDisk: f[5]]
  }
  return shards
}

// With BEFORE: the before build's archived mutation/<area>.json files, copied from that build of this job into
// mutation-before/. The directory is this node's: a node that needs them fetches them itself.
def fetchBefore() {
  copyArtifacts projectName: env.JOB_NAME, selector: specific((params.BEFORE ?: '').trim()),
                filter: 'mutation/*.json', target: 'mutation-before', fingerprintArtifacts: false
}

// With BEFORE (Validate, in seconds): the commit the before build ran at, from its archived files
// (ci/mutation.py before, which refuses a before that lacks an area, records no commit or took another sample).
def recordedBeforeSha() {
  fetchBefore()
  def recorded = ''
  withEnv(['AREAS=' + env.MUTATION_AREAS, 'MODE=' + env.MUTATION_MODE, 'SEED=' + (params.SEED ?: '').trim()]) {
    recorded = sh(returnStdout: true, script: 'ci/jenkins-step.sh mutation-before "$PY_IMAGE" -e AREAS -e MODE -e SEED -- ' +
                  'python3 ci/mutation.py before --dir mutation-before/mutation').trim()
  }
  return recorded
}

// With BEFORE (Prepare): that commit in this checkout, which must hold it to tell the changed functions. Exit
// status 2 when it does not: the request fails the same way on every node and is not retried.
def beforeShaInCheckout() {
  def found = ''
  withEnv(['MUTATION_BEFORE_REF=' + env.MUTATION_BEFORE_RECORDED]) {
    found = sh(returnStdout: true, script: 'git rev-parse --verify -q "$MUTATION_BEFORE_REF^{commit}" || ' +
               '{ echo "BEFORE ran at $MUTATION_BEFORE_REF, which this checkout does not hold: name a build of an earlier commit of this branch" >&2; exit 2; }').trim()
  }
  return found
}

def prepareAreas() {
  def lane = 'mutation-prepare'
  twoTries(name: 'Prepare', minutes: PREPARE_MINUTES, label: { int attempt -> mutationLabel() }) { String nodeLabel ->
    timeout(time: PREPARE_MINUTES, unit: 'MINUTES') {
      def base = ''
      if (env.MUTATION_MODE == 'diff') {
        // The lane's clone carries the workspace's objects, so a commit hash names the base in it.
        withEnv(['MUTATION_BASE_REF=' + (params.BASE ?: '').trim()]) {
          base = sh(returnStdout: true, script: 'git rev-parse --verify -q "$MUTATION_BASE_REF^{commit}" || ' +
                    'git rev-parse --verify -q "origin/$MUTATION_BASE_REF^{commit}"').trim()
        }
      }
      // With BEFORE, the lane reads the before build's files from this node's copy, mounted read-only:
      // generate takes exactly their mutant ids (never a sample drawn again) plus the changed functions.
      def beforeDir = ''
      def beforeMount = ''
      if (env.MUTATION_BEFORE_RECORDED) {
        env.MUTATION_BEFORE_SHA = beforeShaInCheckout()
        fetchBefore()
        beforeDir = pwd() + '/mutation-before/mutation'
        beforeMount = '-v ' + beforeDir + ':' + beforeDir + ':ro'
      }
      withEnv(['WHEELHOUSE=' + wheelhouse(), 'MUTATION_BASE_SHA=' + base, 'MUTATION_INPUT=',
               'MUTATION_BEFORE_DIR=' + beforeDir, 'RALPHD_TEST_WAIT_SCALE=' + PREPARE_WAIT_SCALE]) {
        mutationLane(lane, PREPARE_MINUTES, beforeMount, 'prepare')
      }
      def made = '.lanes/' + lane + '/src/mutation'
      def shards = readPlanLines(readFile(made + '/plan.lines'))
      def areas = []
      for (int i = 0; i < shards.size(); i++) {
        if (!areas.contains(shards[i].area)) {
          areas << shards[i].area
        }
      }
      // What the shards and the merge read, outside the lane's tree: the trees of the areas that have shards
      // (not the test-run files) and every manifest and the plan.
      sh 'rm -rf mutation-prep && mkdir mutation-prep && cp ' + made + '/plan.json mutation-prep/'
      for (int i = 0; i < areas.size(); i++) {
        sh 'cp -R ' + made + '/' + areas[i] + ' mutation-prep/' + areas[i] + ' && rm -f mutation-prep/' + areas[i] + '/junit.xml'
        stash name: 'mutation-tree-' + areas[i], includes: 'mutation-prep/' + areas[i] + '/**'
      }
      stash name: 'mutation-plan', includes: 'mutation-prep/plan.json, mutation-prep/*/manifest.json', allowEmpty: true
      // The shard cleanup's scripts, from this commit: cleanShard runs them from this stash, so it runs on a node
      // whose checkout failed too.
      stash name: 'mutation-clean', includes: 'ci/jenkins-shard-clean.sh, ci/jenkins-reap.sh'
      planShards = shards
      shardAreas = areas
    }
  }
  if (!planShards) {
    echo 'no area has a mutant to run: nothing to shard'
  }
}

// A shard's bound: twice the target the plan packed it to, and half an hour for the venv and the clean pass.
def shardBound() {
  return (int) (Double.parseDouble(env.MUTATION_SHARD_MINUTES) * 2) + 30
}

// One branch of Shards: the shard's own node, checkout, clean workspace, venv and mutants, its result stashed.
def shardBranch(Map shard) {
  return {
    twoTries(name: shard.id, minutes: shardBound(), exclusive: true, clean: { cleanShard(shard.id) },
             label: { int attempt -> mutationLabel() }) { String nodeLabel ->
      timeout(time: shardBound(), unit: 'MINUTES') {
        // The node first (ci/node-health, docs/ci.md "Node health"): its docker daemon answers, and the
        // workspace's file system and the docker root hold the plan's peak disk for this shard (NODE_EXTRA_DISK_GB)
        // on top of the site's minimum. A node that does not fails this try now, with status 75, before the
        // venv, the clean pass or any test.
        nodeHealthCheck(shard.peakDisk)
        unstash 'mutation-tree-' + shard.area
        withEnv(['WHEELHOUSE=' + wheelhouse(), 'RALPHD_TEST_WAIT_SCALE=' + SHARD_WAIT_SCALE]) {
          def input = pwd() + '/mutation-prep'
          withEnv(['MUTATION_INPUT=' + input]) {
            mutationLane('mutation-' + shard.id, shardBound(), '-v ' + input + ':' + input + ':ro',
                         'shard ' + shard.area + ' ' + shard.start + ' ' + shard.count + ' ' + shard.id)
          }
        }
        sh 'mkdir -p mutation-shards && cp .lanes/mutation-' + shard.id + '/src/mutation/shards/' + shard.id + '.json mutation-shards/'
        stash name: 'mutation-shard-' + shard.id, includes: 'mutation-shards/' + shard.id + '.json'
        if (!resultStashes.contains('mutation-shard-' + shard.id)) {
          resultStashes << 'mutation-shard-' + shard.id
        }
      }
    }
  }
}

// After every try of a shard, on its node (onNode's finally, however the try ended: after the stash of its
// result, after the classifier read a failed try's log, and after a timeout, an abort or a failed checkout too):
// ci/jenkins-shard-clean.sh, run from Prepare's stash of it in the node's temporary directory (not from the
// checkout, which a try may not have), removes the shard's lane container and any volume of it (its scratch, ms-*
// in the container's own temp directory, goes with the container), its lane workspace .lanes/mutation-<id> with
// the mutant tree and the bytecode the runs compiled into it, the unstashed trees (mutation-prep), the result copy
// (mutation-shards) and the tries' logs (.tries), and any lane container an earlier build of this job left
// running on the node (one this build's own label filter cannot match: a build Jenkins killed outright runs no
// cleanup at all) and any .lanes/mutation-* such a build left in this job's other workspaces there (@<n>) that no
// running container mounts, and prints one line: the node, the free space of the workspace's file system, any
// .lanes/mutation-* still left in this job's workspaces there and the earlier builds' containers and lanes it removed. What it cannot
// remove it names on that line; an error of its own never fails the build, but the agent's closed channel fails the
// block as a lost agent (judgedAgentLoss). The job workspace itself goes after it
// (cleanJobWorkspace).
def cleanShard(String id) {
  try {
    def scripts = pwd(tmp: true) + '/ralphd-shard-clean'
    dir(scripts) {
      unstash 'mutation-clean'
    }
    withEnv(['BUILD_TAG=' + env.BUILD_TAG + '-mutation-' + id,
             'RALPHD_RUN_ID=' + env.BUILD_TAG.toLowerCase().replaceAll('[^a-z0-9_.-]', '-') + '-mutation-' + id,
             'SHARD_CLEAN=' + scripts, 'MUTATION_BUILD_TAG=' + env.BUILD_TAG]) {
      sh 'sh "$SHARD_CLEAN/ci/jenkins-shard-clean.sh" ' + id
    }
  } catch (err) {
    passOnAgentOrAbort(err)
    echo 'ralphd shard cleanup: ' + id + ' on ' + env.NODE_NAME + ': the cleanup did not run (' + firstErrorLine(err) + '); the build goes on'
  }
}

def runShards() {
  def branches = [:]
  for (int i = 0; i < planShards.size(); i++) {
    branches[planShards[i].id] = shardBranch(planShards[i])
  }
  if (branches) {
    parallel branches
  }
}

// Merge: each area's shard results into mutation/<area>.json, archived with the plan. With BEFORE each area's
// result is also compared with the before build's (ci/mutation.py finalize): the comparison is in the archived
// file whatever the verdict, and the build fails once every area is done and archived, when any area failed
// (exit 1: its score dropped by more than the before's threshold) or was refused (exit 2). A Merge whose agent
// Jenkins lost is recorded, its node excluded, and runs again from the start on another node (keptOutBlock):
// each run starts with an empty failure list (the script sandbox refuses Collection.clear, so it is reassigned).
def mergeAreas() {
  if (!planShards) {
    echo 'nothing to merge: no area had a mutant to run'
    return
  }
  def failedAreas = []
  keptOutBlock('Merge', []) {
    failedAreas = []
    timeout(time: SMALL_STEP_MINUTES, unit: 'MINUTES') {
      unstash 'mutation-plan'
      for (int i = 0; i < resultStashes.size(); i++) {
        unstash resultStashes[i]
      }
      def before = (params.BEFORE ?: '').trim()
      if (before) {
        fetchBefore()
      }
      // The step container writes as uid 1000: the directory it writes into is open to it.
      sh 'mkdir -p mutation mutation-plan && chmod 777 mutation && cp mutation-prep/plan.json mutation-plan/'
      for (int a = 0; a < shardAreas.size(); a++) {
        def area = shardAreas[a]
        def results = ''
        for (int i = 0; i < planShards.size(); i++) {
          if (planShards[i].area == area) {
            results += ' mutation-shards/' + planShards[i].id + '.json'
          }
        }
        def compareWith = before ? ' --before mutation-before/mutation/' + area + '.json' : ''
        def status = sh(returnStatus: true, script: 'ci/jenkins-step.sh mutation-merge "$PY_IMAGE" -- python3 ci/mutation.py finalize --manifest mutation-prep/' +
                        area + '/manifest.json --sha ' + env.MUTATION_SHA + compareWith + ' --out mutation/' + area + '.json' + results)
        if (status != 0) {
          failedAreas << (area + ' (exit ' + status + (status == 1 ? ': its score dropped by more than the before threshold' : ': the pair or the results were refused') + ')')
        }
      }
      archiveArtifacts artifacts: 'mutation/*.json, mutation-plan/plan.json', allowEmptyArchive: failedAreas.size() > 0
    }
  }
  if (failedAreas) {
    error('the mutation comparison failed for: ' + failedAreas.join(', '))
  }
}

// What the build records of its failed tries, however it ended (the pipeline's post step, so a shard that fails the
// build in Shards is on the record too): retried.tsv, archived, one tab-separated line per failed try, retried or
// not (retriedLines), and the build's log, page and description: the failed tries, the nodes the build kept out
// of its later requests and why, and each block that passed only on its second try. The file is written first, on
// a node outside the exclusions (keptOutBlock, publishRecord), so a record whose own agent Jenkins lost is a failed
// try of the record: its node excluded, the file written on another node with that line in it, and the log, page
// and description, which follow, name it too. A try of the record that failed after the file it archived was
// written, or before any file was archived (its cleanup losing the agent after the archive, the archive itself
// failing), leaves the archived file other than the record of every failed try (recordArchived against
// retriedLines): the record is then published once more
// (`record-again`), off the nodes the record failed on, and that file holds every failed try before it. A
// record-again that fails in turn leaves the file short again: the record is published once more while it is short
// and its last publication failed on a node none before it kept out (recordMayPublishAgain), so the publications
// end. It runs no test and is no second try of a failed block. It never fails the build.
def reportRetries() {
  // a build that never got past Validate without a failed try has nothing to record, and asks for no node for it
  if (failedTries || planShards) {
    publishRecord('record', [])
    def avoided = null
    while (recordArchived != retriedLines() && recordMayPublishAgain(avoided)) {
      avoided = recordFailedNodes()
      echo 'ralphd record: the archived retried.tsv is not the record of every failed try; publishing it once ' +
           'more, off the nodes the record failed on (' + (avoided ? avoided.join(', ') : 'none') + ')'
      publishRecord('record-again', avoided)
    }
  }
  def lines = retriedLines()
  echo lines ? 'failed tries (a stage with a node in its third column passed on a second try, on another agent):\n' + lines.join('\n') : 'no try failed'
  if (retriedStages) {
    def passed = []
    for (int i = 0; i < retriedStages.size(); i++) {
      def r = retriedStages[i]
      passed << (r.stage + ': failed on ' + r.failed + ', passed on ' + r.node + ' (' + r.error + ')')
    }
    echo 'passed only on a second try:\n' + passed.join('\n')
  }
  def excluded = []
  for (int i = 0; i < excludedNodes.size(); i++) {
    excluded << (excludedNodes[i].node + ' (' + excludedNodes[i].stage + ': ' + excludedNodes[i].reason + ')')
  }
  if (excluded) {
    echo 'excluded from the rest of the build:\n' + excluded.join('\n')
  }
  try {
    if (lines) {
      def failedStages = []
      for (int i = 0; i < failedTries.size(); i++) {
        if (!failedStages.contains(failedTries[i].stage)) {
          failedStages << failedTries[i].stage
        }
      }
      currentBuild.description = (currentBuild.description ? currentBuild.description + '; ' : '') +
                                 'failed tries: ' + failedStages.join(', ') + (excluded ? '; excluded nodes: ' + excludedNodeNames().join(', ') : '')
      addSummary(icon: 'symbol-warning-outline plugin-ionicons-api',
                 text: 'Failed tries: ' + htmlText(lines.join('; ').replace('\t', ' / ')) +
                       (excluded ? ' Excluded from the rest of the build: ' + htmlText(excluded.join('; ')) : ''))
    }
  } catch (err) {
    echo 'the build page could not name the failed tries (' + firstErrorLine(err) + '); they are in the log above'
  }
}

// The lines of the retried.tsv this build last archived (null: none archived yet).
@Field def recordArchived = null

// retried.tsv written with every failed try so far and archived, by the node block `name` (keptOutBlock, avoiding
// the nodes in avoid as well as the build's exclusions); recordArchived keeps its lines. A failure is
// logged (and is a failed try of `name`, in the log, page and description): it never fails the build.
def publishRecord(String name, List avoid) {
  try {
    timeout(time: SMALL_STEP_MINUTES, unit: 'MINUTES') {
      keptOutBlock(name, avoid) {
        def now = retriedLines()
        writeFile file: 'retried.tsv', text: now ? now.join('\n') + '\n' : ''
        archiveArtifacts artifacts: 'retried.tsv', allowEmptyArchive: true
        recordArchived = now
      }
    }
  } catch (err) {
    echo 'the record of the failed tries could not be archived (' + firstErrorLine(err) + '); it is in the log below'
  }
}

// Whether the record, whose archived file is short of a failed try, is published (once more): never when its last
// try was aborted or ran past its bound (an abort is not run again); else always after the first publication
// (avoided: null), and after a record-again that kept out `avoided` only when a try of the record failed since on a
// node outside them. The next one keeps that node out too, so each node of the label fails it at most once (the
// plain label is asked only once the exclusions left nothing placed within RETRY_AGENT_MINUTES), and the loop ends.
def recordMayPublishAgain(List avoided) {
  def last = failedTries ? failedTries[failedTries.size() - 1] : null
  if (last != null && (last.stage == 'record' || last.stage == 'record-again') && last.cls == 'aborted') {
    return false
  }
  if (avoided == null) {
    return true
  }
  def now = recordFailedNodes()
  for (int i = 0; i < now.size(); i++) {
    if (!avoided.contains(now[i])) {
      return true
    }
  }
  return false
}

// The nodes a try of the record (record or record-again) failed on, each once.
def recordFailedNodes() {
  def nodes = []
  for (int i = 0; i < failedTries.size(); i++) {
    def r = failedTries[i]
    if ((r.stage == 'record' || r.stage == 'record-again') && r.node && !nodes.contains(r.node)) {
      nodes << r.node
    }
  }
  return nodes
}

// retried.tsv's lines, one per failed try: the stage, the node it failed on, the node the block then passed on
// (empty when it was not run again, or failed again), the error, the class (infrastructure, test, refused or
// aborted), the reason (ci/failure_class.py), the try (1 or 2) and `excluded` when that node joined the build's
// exclusion list (it failed its health check or lost its agent).
def retriedLines() {
  def lines = []
  for (int i = 0; i < failedTries.size(); i++) {
    def r = failedTries[i]
    lines << r.stage + '\t' + r.node + '\t' + r.retry + '\t' + r.error.replace('\t', ' ') + '\t' + r.cls +
             '\t' + r.reason.replace('\t', ' ') + '\t' + r.attempt + '\t' + (r.excluded ? 'excluded' : '')
  }
  return lines
}

// Text for the build page's HTML summary.
def htmlText(String s) {
  return s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
}

pipeline {
  agent none

  options {
    ansiColor('xterm')
    timestamps()
    buildDiscarder(logRotator(daysToKeepStr: '14'))
    timeout(time: 72, unit: 'HOURS')
    // A build with BEFORE copies an earlier build's mutation/*.json from this job (fetchBefore). Copy Artifact finds
    // no project, not even this one, unless the source job names the copier's absolute name here.
    copyArtifactPermission('/ralphd/mutation')
    // One build of this job at a time: a newer build waits in the queue, holding no executor, until the running
    // one ends. Each shard sizes its children for a whole node, and shardNode keeps two shards of one build off
    // one node; this keeps a second build's shards off it too. No lock, no resource another job takes.
    disableConcurrentBuilds()
  }

  parameters {
    string(name: 'BRANCH', defaultValue: 'main',
           description: 'The branch of the repository this pipeline is read from, and the tip SHA defaults to')
    string(name: 'SHA', defaultValue: '',
           description: 'The commit whose mutants are run (7 to 40 hex digits). Empty: the tip of BRANCH')
    string(name: 'AREAS', defaultValue: '',
           description: 'Areas of tests/data/layers/area-table.json, space or comma separated, or `all`. Required: a build without it stops in Validate')
    choice(name: 'MODE', choices: ['sample', 'diff'],
           description: 'sample: every mutant of an area of at most 3,000, else a seeded 20 % of each file. diff: only the mutants of the functions changed since BASE')
    string(name: 'SEED', defaultValue: '1',
           description: 'The sample seed (MODE=sample). The same seed over the same source gives the same mutants')
    string(name: 'BASE', defaultValue: '',
           description: 'MODE=diff: the commit or branch the changed functions are measured from. Required for diff')
    string(name: 'BEFORE', defaultValue: '',
           description: 'The build number of an earlier build of this job, whose results are the before side of the paired check. Empty: none')
    string(name: 'SHARD_MINUTES', defaultValue: '',
           description: 'The shard target in minutes: the planner packs each area into the fewest shards that fit it. Empty: the site default (RALPHD_CI_MUTATION_SHARD_MINUTES), else 120')
    string(name: 'SLOWEST_NODE_FACTOR', defaultValue: '',
           description: 'How many times slower than the node the plan figures were measured on the slowest node of the mutation class runs a shard (at least 1); every shard is sized to fit SHARD_MINUTES at that rate. Empty: the site default (RALPHD_CI_MUTATION_SLOWEST_FACTOR), else 1')
    string(name: 'MUTATION_LABEL', defaultValue: '',
           description: 'Agent label of the mutation class. Empty: the site default (RALPHD_CI_MUTATION_LABEL), else the heavy label')
    string(name: 'HEAVY_LABEL', defaultValue: '',
           description: 'Agent label of the heavy class, which the mutation class falls back to. Empty: the site default (RALPHD_CI_HEAVY_LABEL), else the extended agents')
    string(name: 'DOCKER_CREDENTIALS_ID', defaultValue: 'dockerhub-pull',
           description: 'Jenkins username/password credential (a pull-only Docker Hub token) every node logs in with. Empty: anonymous pulls')
  }

  environment {
    PY_IMAGE = 'python:3.12.3@sha256:3966b81808d864099f802080d897cef36c01550472ab3955fdd716d1c665acd6'
  }

  stages {
    stage('Validate') {
      steps {
        script {
          validateParameters()
        }
      }
    }

    stage('Prepare') {
      steps {
        script {
          prepareAreas()
        }
      }
    }

    stage('Shards') {
      steps {
        script {
          runShards()
        }
      }
    }

    stage('Merge') {
      steps {
        script {
          mergeAreas()
        }
      }
    }
  }

  // Every build records its failed tries, whatever stage ended it.
  post {
    always {
      script {
        reportRetries()
      }
    }
  }
}
