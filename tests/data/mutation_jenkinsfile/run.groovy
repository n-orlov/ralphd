// groovy run.groovy <Jenkinsfile> <stubs> <scenarios.json>: each scenario runs the Jenkinsfile's shardBranch for one
// shard whose lane step fails with the scenario's exit status on its first try (and passes on a second one when the
// scenario says so), then reportRetries, and prints one RESULT line. Requests for the classifier go to the driver on
// stdout (CLASSIFY lines) and are answered on stdin, one line each.
import groovy.json.JsonOutput
import groovy.json.JsonSlurper

def jenkinsfile = new File(args[0]).getText('UTF-8')
def prefix = jenkinsfile.substring(0, jenkinsfile.indexOf('\npipeline {'))
def stubs = new File(args[1]).getText('UTF-8')
def scenarios = new JsonSlurper().parse(new File(args[2]))
def reader = new BufferedReader(new InputStreamReader(System.in, 'UTF-8'))
def body = '''
probe.io = io
probe.scenario = scenario.id
probe.fleet = ['node-a': ['mutation-class', 'ralphd-dedicated'], 'node-b': ['mutation-class', 'ralphd-dedicated']]
env.BUILD_TAG = 'jenkins-mutation-1'
env.MUTATION_SHARD_MINUTES = '120'
def lanes = [0]
probe.laneHook = { node ->
  lanes[0]++
  if (lanes[0] == 1 || !scenario.secondPasses) { throw new AbortException('script returned exit code ' + scenario.status) }
}
def threw = null
try {
  shardBranch([id: 'spend-01', area: 'spend', start: 0, count: 2, peakDisk: '1']).call()
} catch (AbortException e) { threw = e.message }
reportRetries()
println 'RESULT\\t' + JsonOutput.toJson([id: scenario.id, threw: threw, placed: probe.placed, tsv: probe.tsv, summary: probe.summary,
  log: probe.log, excluded: excludedNodeNames(), lanes: lanes[0], description: currentBuild.description])
System.out.flush()
'''
for (scenario in scenarios) {
  def shell = new GroovyShell(new Binding([env: [:], params: [DOCKER_CREDENTIALS_ID: '', MUTATION_LABEL: 'mutation-class', SEED: '1'],
                                           currentBuild: [description: null], scm: [userRemoteConfigs: []],
                                           io: reader, scenario: scenario]))
  def script = shell.parse(prefix + '\n' + stubs + '\ndef exercise() {\n' + body + '\n}\n')
  System.metaClass.static.currentTimeMillis = { -> script.probe.clock }
  try {
    script.exercise()
  } finally {
    GroovySystem.metaClassRegistry.removeMetaClass(System)
  }
}
println 'DONE'
