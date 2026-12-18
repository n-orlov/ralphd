// The Jenkins steps and classes ci/mutation.Jenkinsfile's functions call, as a harness around them: appended to the
// Jenkinsfile's own code (everything before its `pipeline {`), so twoTries, shardBranch, classifyFailure and
// reportRetries run unchanged as Groovy. Nothing here knows what a retry, a class or a summary is: a step is a
// placement on a fleet of named nodes, a shell step that a scenario may fail, a file written, a summary added.
import groovy.json.JsonOutput
import groovy.json.JsonSlurper

class FlowInterruptedException extends Exception {
  List causes; boolean actual
  FlowInterruptedException(boolean actual, Object... causes) { super((String) null); this.actual = actual; this.causes = causes as List }
}
class RemovedNodeCause { String toString() { 'RemovedNodeCause' } }
class ChannelClosedException extends IOException { ChannelClosedException(String m) { super(m) } }
class AbortException extends RuntimeException { AbortException(String m) { super(m) } }
class NoNodeQueued extends RuntimeException { String label; NoNodeQueued(String l) { super('queued: ' + l); label = l } }

// laneHook: called with the node name at each lane step (the shard's clean pass and mutants) and may throw.
// files: what the pipeline wrote (writeFile), by path. classify: asks the harness's driver to run the classifier.
@Field def probe = [laneHook: null, tsv: '', log: [], clock: 0L, busy: [], placed: [], archived: [:], summary: [],
                    fleet: [:], inParallel: 0, offline: [], files: [:], io: null, scenario: '', commands: []]

def plog(String s) { probe.log << s }
def echo(String s) { plog('echo: ' + s) }
def error(String s) { throw new AbortException(s) }
def agent() { return 'agent-condition' }
def isAgentError(Throwable t) {
  if (t instanceof FlowInterruptedException) { return t.causes.any { it instanceof RemovedNodeCause } && !t.actual }
  return t instanceof ChannelClosedException
}
def retry(Map m, Closure body) {
  int n = 0
  while (true) {
    n++
    try { return body() } catch (Throwable t) {
      if (!(m.conditions?.contains('agent-condition') && isAgentError(t)) || n >= m.count) { throw t }
    }
  }
}
def timeout(Map m, Closure c) { c() }
def sleep(Map m) { probe.clock += (m.time as long) * 1000L }
def waitUntil(Map m, Closure c) {
  int n = 0
  while (!c()) {
    probe.clock += 15000L
    if (++n > 100000) { throw new AssertionError('waits forever') }
  }
}
def labelTokens(String e) {
  def toks = []; int i = 0
  while (i < e.length()) {
    def ch = e[i]
    if (ch == ' ') { i++; continue }
    if (e.startsWith('&&', i) || e.startsWith('||', i)) { toks << e.substring(i, i + 2); i += 2; continue }
    if (ch in ['(', ')', '!']) { toks << ch; i++; continue }
    if (ch == '"') {
      def sb = new StringBuilder(); i++
      while (e[i] != '"') { if (e[i] == '\\') { i++ }; sb << e[i]; i++ }
      i++; toks << ['atom', sb.toString()]; continue
    }
    def m = (e.substring(i) =~ /^[A-Za-z0-9_.-]+/)
    m.find(); toks << ['atom', m.group()]; i += m.group().length()
  }
  return toks
}
def labelEval(List toks, int[] at, Set labels) {
  def v = labelAnd(toks, at, labels)
  while (at[0] < toks.size() && toks[at[0]] == '||') { at[0]++; v = labelAnd(toks, at, labels) || v }
  return v
}
def labelAnd(List toks, int[] at, Set labels) {
  def v = labelNot(toks, at, labels)
  while (at[0] < toks.size() && toks[at[0]] == '&&') { at[0]++; def w = labelNot(toks, at, labels); v = v && w }
  return v
}
def labelNot(List toks, int[] at, Set labels) {
  def t = toks[at[0]]
  if (t == '!') { at[0]++; return !labelNot(toks, at, labels) }
  if (t == '(') { at[0]++; def v = labelEval(toks, at, labels); assert toks[at[0]] == ')'; at[0]++; return v }
  at[0]++; return labels.contains(t[1])
}
def matches(String expr, String node) {
  def labels = (probe.fleet[node] + [node]) as Set
  int[] at = [0]
  def v = labelEval(labelTokens(expr), at, labels)
  assert at[0] == labelTokens(expr).size(): 'unparsed label ' + expr
  return v
}
def node(String label, Closure body) {
  def free = probe.fleet.keySet().findAll { !probe.busy.contains(it) && !probe.offline.contains(it) && matches(label, it) }
  if (!free) {
    if (probe.inParallel > 0) { throw new NoNodeQueued(label) }
    throw new AssertionError('waits forever: no node of ' + label)
  }
  def n = free.iterator().next()
  probe.busy << n
  probe.placed << [label: label, node: n]
  def before = env.NODE_NAME
  env.NODE_NAME = n
  try { body() } finally { env.NODE_NAME = before; probe.busy.remove(n) }
}
def parallel(Map branches) {
  probe.inParallel++
  try {
    for (k in branches.keySet().findAll { it != 'failFast' }) { branches[k].call() }
  } finally { probe.inParallel-- }
}
// a shell step: the lane's step runs the scenario's hook; every other one succeeds and prints nothing
def sh(String s) {
  probe.commands << s
  if (s.startsWith('ci/jenkins-lane.sh') && probe.laneHook) { probe.laneHook.call(env.NODE_NAME) }
  return ''
}
def sh(Map m) {
  probe.commands << ('' + m.script)
  if (m.returnStdout && m.script.contains('ci/failure_class.py')) {
    // the classifier runs where the pass's workspace is: the driver runs it with the arguments the pipeline built
    println 'CLASSIFY\t' + JsonOutput.toJson([id: probe.scenario, node: env.NODE_NAME, script: m.script, files: probe.files])
    System.out.flush()
    return new JsonSlurper().parseText(probe.io.readLine())
  }
  if (m.returnStatus) { return 0 }
  return ''
}
def writeFile(Map m) { probe.files[m.file] = m.text; if (m.file == 'retried.tsv') { probe.tsv = m.text } }
def readFile(String f) { '' }
def deleteDir() { }
def dir(String d, Closure c) { c() }
def pwd(Map m = [:]) { '/tmp/ws' }
def withEnv(List l, Closure c) { c() }
def checkout(Object o) { [GIT_COMMIT: 'abc'] }
def stash(Map m) {}
def unstash(String s) {}
def archiveArtifacts(Map m) { probe.archived[m.artifacts] = true }
def addSummary(Map m) { probe.summary << m.text }
