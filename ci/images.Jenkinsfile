// The heavy images of ralphd CI, built natively once per architecture and published to the registry:
// the pipeline of the site's images job (RALPHD_CI_IMAGES_JOB; see docs/ci.md "The image job").
//
// Every image is a heavy BASE (the OS, the dependencies, the browser; tagged by a hash of its own
// inputs, never by the wheel or the source) under a thin TOP (the wheel and a copy, built on the node
// that needs it in seconds and never pushed). This job publishes the bases, the git image and the lane
// images; the main pipeline's Prepare only checks the registry and, when something is missing, runs
// this job and waits for it. Nothing here emulates an architecture.
//
//   Check    any amd64 node: which heavy images the registry does not serve for PLATFORMS yet
//   Build    PARALLEL: one stage per architecture, each on any node of its architecture label,
//            building that architecture's half of every missing image natively and pushing it
//   Merge    any amd64 node: `buildx imagetools create` makes each tag serve both halves
//
// Triggers: the nightly timer (builds from main, skips what the registry already serves), a run by
// hand (FORCE rebuilds what is served, ROLES limits it, REF picks the commit), and the main
// pipeline's Prepare when a base is missing. The agents provide only the docker daemon, the docker
// CLI, git and a POSIX sh. The two architecture labels and the registry are site settings (Jenkins
// environment, set by the site's configuration as code), never node names here.
import groovy.transform.Field

@Field def toBuild = [:]

def amd64Label() {
  return (params.AMD64_AGENT_LABEL ?: env.RALPHD_CI_AMD64_LABEL ?: '').trim() ?: 'amd64 && docker'
}

def arm64Label() {
  return (params.ARM64_AGENT_LABEL ?: env.RALPHD_CI_ARM64_IMAGE_AGENT_LABEL ?: env.RALPHD_CI_ARM64_LABEL ?: '').trim() ?: 'arm64 && docker'
}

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

// This build's one decision (ci/jenkins-deps-cache.sh, ci/deps_cache.py), taken on its first node: the cache is used only when
// it is configured and its one bounded health request answered 2xx, or when no health URL is set. Anything
// else logs one fallback line and the whole build uses the public indexes. Sets CI_DEPS_PIP_INDEX_URL and
// CI_DEPS_NPM_REGISTRY for every later node of the build (the wheelhouse, the images); empty means the public index.
// Any later node of the build keeps the first decision. Triggered with DEPS_DECIDED (the Jenkinsfile's Prepare, on
// a registry miss), the build takes the parent's decision as it is and makes no request of its own.
def decideDepsCache() {
  if (env.CI_DEPS_DECIDED == 'true') {
    return
  }
  if (params.DEPS_DECIDED) {
    // Triggered by a build that already decided (the Jenkinsfile's Prepare): its choice, as it is. No health
    // request and no site value: an empty index is the public one, so a parent's fallback stays a fallback.
    env.CI_DEPS_PIP_INDEX_URL = (params.DEPS_PIP_INDEX_URL ?: '').trim()
    env.CI_DEPS_NPM_REGISTRY = (params.DEPS_NPM_REGISTRY ?: '').trim()
    env.CI_DEPS_DECIDED = 'true'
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

def registryAuthId() {
  return (params.REGISTRY_CREDENTIALS_ID ?: env.RALPHD_CI_REGISTRY_CREDENTIALS_ID ?: '').trim()
}

def platforms() {
  return (params.PLATFORMS ?: 'linux/amd64,linux/arm64').trim()
}

def wants(String platform) {
  return platforms().tokenize(', ').contains(platform)
}

// Docker Hub pull login (the pull-only credential, a throwaway DOCKER_CONFIG), as the main pipeline does.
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
    if (err.getClass().getSimpleName() == 'FlowInterruptedException') {
      throw err
    }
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

// The registry login for the push, around the block; the login is removed afterwards. Only this job pushes
// (the main pipeline only pulls, anonymously), and the credential lives only where this job can read it, so
// a missing credential or a failed login stops the build here instead of an anonymous push failing later.
def withRegistryPush(Closure body) {
  def id = registryAuthId()
  if (!id) {
    error('no registry credential: set REGISTRY_CREDENTIALS_ID or RALPHD_CI_REGISTRY_CREDENTIALS_ID; the registry refuses anonymous pushes')
  }
  def cfg = env.DOCKER_CONFIG ?: (pwd(tmp: true) + '/docker-config')
  def fresh = !env.DOCKER_CONFIG
  withEnv(['DOCKER_CONFIG=' + cfg, 'IMAGE_REGISTRY=' + imageRegistry()]) {
    withCredentials([usernamePassword(credentialsId: id, usernameVariable: 'REGISTRY_AUTH_USER', passwordVariable: 'REGISTRY_AUTH_PASS')]) {
      sh 'ci/jenkins-registry-login.sh login'
    }
  }
  try {
    withEnv(['DOCKER_CONFIG=' + cfg]) {
      body()
    }
  } finally {
    withEnv(['DOCKER_CONFIG=' + cfg, 'IMAGE_REGISTRY=' + imageRegistry()]) {
      sh 'ci/jenkins-registry-login.sh logout'
      if (fresh) {
        sh 'rm -rf "$DOCKER_CONFIG" || true'
      }
    }
  }
}

// A node of `label`, on a clean checkout of REF (first: the login script is part of it, and a node new to
// this job has no workspace yet), logged in to Docker Hub, with this node's wheelhouse. Every stage takes
// one node at a time and releases it before the next stage asks for one: no stage waits for an executor
// while it holds another, so two-executor nodes never deadlock the job (or the build that started it).
def onNode(String label, Closure body) {
  node(label) {
    try {
      checkout([$class: 'GitSCM', branches: [[name: (params.REF ?: 'main').trim()]],
                userRemoteConfigs: scm.userRemoteConfigs])
      withDockerAuth {
        sh 'ci/jenkins-reap.sh'
        sh 'git clean -ffdxq'
        env.WHEELHOUSE_LOCK = sh(returnStdout: true, script: 'ci/jenkins-wheelhouse.sh lock').trim()
        decideDepsCache()
        sh 'ci/jenkins-wheelhouse.sh build'
        body()
      }
    } finally {
      cleanJobWorkspace()
    }
  }
}

// Removes this node's job workspace and its @tmp sibling when the node block ends, passed or failed: an agent
// keeps no build's checkout. Only this job's own workspace goes; the per-agent caches beside it (the wheelhouse)
// and any other job's workspace stay. Containers write into the workspace as another uid, so the reap hands it
// back first. Never fails the build: a cleanup that cannot finish says so, and the next build's reap and
// `git clean` still start it clean. An abort or a timeout is not a cleanup failure and goes on.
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
      throw err
    }
    echo 'workspace cleanup on ' + env.NODE_NAME + ' did not finish (' + err + '); the build goes on'
  }
}

// One run of ci/jenkins-images.sh on this node (IMAGES_MODE, see the script), heavy images only. Check reads
// the registry anonymously; the half and merge steps push, logged in.
def runImages(Map o) {
  def out = ''
  def run = {
    withEnv(['IMAGE_REGISTRY=' + imageRegistry(), 'IMAGE_PLATFORMS=' + (o.platforms ?: ''),
             'IMAGES_MODE=' + (o.mode ?: ''), 'IMAGES_PLATFORM=' + (o.platform ?: ''),
             'IMAGES_HEAVY=1', 'IMAGES_FORCE=' + (params.FORCE ? '1' : ''),
             'L2_IMAGE_ROLES=' + (params.ROLES ?: '').trim()]) {
      out = sh(returnStdout: true, script: 'ci/jenkins-images.sh')
    }
  }
  if (o.mode == 'check') {
    run()
  } else {
    withRegistryPush(run)
  }
  return out
}

pipeline {
  agent none

  options {
    ansiColor('xterm')
    timestamps()
    buildDiscarder(logRotator(daysToKeepStr: '14'))
    disableConcurrentBuilds()
    timeout(time: 120, unit: 'MINUTES')
  }

  parameters {
    string(name: 'REF', defaultValue: 'main',
           description: 'The commit or branch the images are built from (their inputs are Dockerfiles and requirements files, so main is right for the nightly run)')
    string(name: 'ROLES', defaultValue: '',
           description: 'Space separated roles or lane images to build (base-worker, git, lane-browser). Empty: all of them')
    booleanParam(name: 'FORCE', defaultValue: false,
                 description: 'Rebuild and republish images the registry already serves for the platform')
    string(name: 'PLATFORMS', defaultValue: 'linux/amd64,linux/arm64',
           description: 'The platforms to publish. A run that needs only amd64 (the gate) names linux/amd64 and pays nothing for arm64')
    string(name: 'AMD64_AGENT_LABEL', defaultValue: '',
           description: 'Agent label of the amd64 build stage. Empty: the site default (RALPHD_CI_AMD64_LABEL in the Jenkins environment)')
    string(name: 'ARM64_AGENT_LABEL', defaultValue: '',
           description: 'Agent label of the arm64 build stage. Empty: the site default (RALPHD_CI_ARM64_IMAGE_AGENT_LABEL in the Jenkins environment)')
    string(name: 'IMAGE_REGISTRY', defaultValue: '',
           description: 'Registry the images are pushed to. Empty: the site default (RALPHD_CI_IMAGE_REGISTRY)')
    string(name: 'REGISTRY_CREDENTIALS_ID', defaultValue: '',
           description: 'Jenkins username/password credential for the push. Empty: the site default (RALPHD_CI_REGISTRY_CREDENTIALS_ID)')
    string(name: 'DOCKER_CREDENTIALS_ID', defaultValue: 'dockerhub-pull',
           description: 'Jenkins username/password credential (a pull-only Docker Hub token) every node logs in with. Empty: anonymous pulls')
    string(name: 'WHEELHOUSE_DIR', defaultValue: '',
           description: 'Directory the dependency wheelhouses are cached under on each agent. Empty: a .ralphd-wheelhouse directory beside the agent job workspaces')
    string(name: 'DEPS_PIP_INDEX_URL', defaultValue: '',
           description: 'The pip index of the site dependency cache the wheelhouse and the images build from. Empty: the site default (RALPHD_CI_PIP_INDEX_URL), else the public index')
    string(name: 'DEPS_NPM_REGISTRY', defaultValue: '',
           description: 'The npm registry of the site dependency cache the images build from. Empty: the site default (RALPHD_CI_NPM_REGISTRY), else the public registry')
    string(name: 'DEPS_HEALTH_URL', defaultValue: '',
           description: 'A URL that answers 2xx while the dependency cache is up. The build asks it once; anything else uses the public indexes for the whole build. Empty: the site default (RALPHD_CI_DEPS_HEALTH_URL), else a configured cache is used unchecked')
    booleanParam(name: 'DEPS_DECIDED', defaultValue: false,
                 description: 'Set by the build that triggers this job: DEPS_PIP_INDEX_URL and DEPS_NPM_REGISTRY are that build\'s own dependency-cache decision, used as they are (empty: the public index), with no health check and no site default')
  }

  triggers {
    // before the main pipeline's nightly (23 2 * * *): the bases are fresh when it runs
    cron('H 2 * * *')
  }

  environment {
    PY_IMAGE = 'python:3.12.3@sha256:3966b81808d864099f802080d897cef36c01550472ab3955fdd716d1c665acd6'
  }

  stages {
    stage('Check') {
      steps {
        script {
          if (!imageRegistry()) {
            error('no image registry: set IMAGE_REGISTRY or RALPHD_CI_IMAGE_REGISTRY, there is nothing to publish to')
          }
          currentBuild.description = (params.FORCE ? 'force ' : '') + platforms() + ' from ' + (params.REF ?: 'main')
          onNode(amd64Label()) {
            def out = runImages([mode: 'check', platforms: platforms()])
            def missing = []
            def lines = out.trim().split('\n')
            for (int i = 0; i < lines.size(); i++) {
              if (lines[i].startsWith('missing=')) {
                missing << lines[i].substring(8).trim()
              }
            }
            echo missing ? ('missing: ' + missing.join(' ')) : 'the registry serves every heavy image'
            toBuild.amd64 = (params.FORCE || missing) && wants('linux/amd64')
            toBuild.arm64 = (params.FORCE || missing) && wants('linux/arm64')
          }
        }
      }
    }

    stage('Build') {
      parallel {
        stage('amd64') {
          when { beforeAgent true; expression { toBuild.amd64 } }
          steps {
            script {
              onNode(amd64Label()) {
                runImages([mode: 'half', platform: 'linux/amd64', platforms: platforms()])
              }
            }
          }
        }
        stage('arm64') {
          when { beforeAgent true; expression { toBuild.arm64 } }
          steps {
            script {
              onNode(arm64Label()) {
                runImages([mode: 'half', platform: 'linux/arm64', platforms: platforms()])
              }
            }
          }
        }
      }
    }

    stage('Merge') {
      when { beforeAgent true; expression { toBuild.amd64 || toBuild.arm64 } }
      steps {
        script {
          onNode(amd64Label()) {
            runImages([mode: 'merge', platforms: platforms()])
          }
        }
      }
    }
  }
}
