#!/usr/bin/env bash
# ci/jenkins-tier.sh <lint|shard <id>|extended <id>|browser-gate|arm64-worker> -- one test tier, exactly as
# the Jenkinsfile's lane runs it: inside the lane's container, as the agent's
# uid, in the lane's own checkout (ci/jenkins-lane.sh). Every step that can
# take real time is wrapped in scripts/run_bounded.sh with the bound the tier
# has always had (docs/ci.md). A tier with results always describes its run
# for Allure (scripts/allure_env.sh) and leaves allure-results-<tier>/ and
# junit-<tier>.xml in the checkout, whatever the tests did. Every venv is made
# offline from the wheelhouse (ci/jenkins-venv.sh): no tier installs from an index.
set -euo pipefail

tier=${1:?"usage: ci/jenkins-tier.sh <lint|shard <id>|extended <id>|browser-gate|arm64-worker>"}
result_name=$tier

describe() {
  local py=python3
  [ -x .venv/bin/python ] && py=.venv/bin/python
  PYTHON=$py scripts/allure_env.sh "allure-results-$result_name" || true
}

report_cpu() {
  echo "cores: $(nproc)"
  if [ -f /sys/fs/cgroup/cpu.max ]; then
    echo "cpu quota (cgroup v2 cpu.max): $(cat /sys/fs/cgroup/cpu.max)"
  else
    echo "cpu quota: not exposed by this cgroup layout"
  fi
}

case "$tier" in
  lint)
    # The full venv (offline, like a shard's): the layout guard's collect-only session imports
    # the test tree's conftests, so it needs pytest and the project, not only ruff.
    scripts/run_bounded.sh 180 "lint venv build" -- ci/jenkins-venv.sh
    # The CI summary shows ruff's own output (ci/jenkins-report.sh).
    # Both checks always run, so one failing never hides the other; the lane fails if either does.
    status=0
    scripts/run_bounded.sh 60 "ruff check" -- .venv/bin/ruff check . --select E9,F63,F7,F821 2>&1 | tee ruff-report.txt || status=1
    # The layout guard (tests.tier_layers.layout_problems): a misplaced test module or a layer
    # marker that contradicts its directory fails lint even when ruff passes. The first run reads
    # the source (standard library only). The second asks a real collect-only session which items
    # carry a layer marker other than their directory's, whatever spelling applied it.
    scripts/run_bounded.sh 180 "layout guard" -- .venv/bin/python ci/check_layout.py 2>&1 | tee -a ruff-report.txt || status=1
    scripts/run_bounded.sh 180 "layout guard, collected markers" -- .venv/bin/python ci/check_layout.py --collect 2>&1 | tee -a ruff-report.txt || status=1
    exit "$status"
    ;;

  shard)
    # One shard of the gate's plan (ci/shard-plan.json, ci/shard_plan.py --shard): the
    # shard's own results and coverage file carry its id, so shards run on different
    # nodes never write the same name. Selection, modules and whether it needs a docker
    # host come from the plan this build resolves (SHARD_TARGET_SECONDS, SHARD_COUNT).
    id=${2:?"usage: ci/jenkins-tier.sh shard <shard id>"}
    result_name=$id
    trap describe EXIT
    spec=$(python3 ci/shard_plan.py --shard "$id")
    mapfile -t spec_lines <<<"$spec"
    marker=${spec_lines[0]#marker=}
    docker_shard=${spec_lines[1]#docker=}
    modules=("${spec_lines[@]:2}")
    echo "shard $id: -m \"$marker\", ${#modules[@]} modules and nodes, docker host: $docker_shard"
    if [ "$docker_shard" = true ]; then
      : "${RALPHD_RUN_ID:?a docker shard tags its images with RALPHD_RUN_ID}"
      trap 'describe; docker image rm -f "ralphd:test-${RALPHD_RUN_ID}" "ralphd:test-${RALPHD_RUN_ID}-base" "ralphd:test-${RALPHD_RUN_ID}-job" >/dev/null 2>&1 || true' EXIT
      workers=()
    else
      workers=(-n "${SHARD_WORKERS:-4}" --dist loadfile)
    fi
    scripts/run_bounded.sh 300 "venv build" -- ci/jenkins-venv.sh
    export PATH="$PWD/.venv/bin:$PATH"
    python -V
    report_cpu
    if [ "$docker_shard" = true ]; then
      docker version --format 'docker client={{.Client.Version}} server={{.Server.Version}}'
    fi
    # The data file's name is the shard's id: the controller combines one file per shard.
    export COVERAGE_FILE="$PWD/.coverage.$id" COVERAGE_CORE=sysmon
    # What a lost worker leaves (ci/xdist_evidence.py, docs/ci.md "Retry"): a timeout record written before
    # pytest-timeout's thread method ends the worker, and the controller's count of workers lost against
    # --max-worker-restart, in the log and in the junit. A fresh directory per try; the bounds are unchanged.
    rm -rf "$PWD/xdist-evidence-$id"
    export RALPHD_CI_EVIDENCE_DIR="$PWD/xdist-evidence-$id"
    scripts/run_bounded.sh 1200 "shard $id" -- python -m pytest -q -p ci.xdist_evidence -m "$marker" "${workers[@]}" --max-worker-restart=2 --timeout=120 --durations=15 --alluredir="allure-results-$id" --junitxml="junit-$id.xml" --cov=ralphd --cov-config=ci/coveragerc --cov-report= "${modules[@]}"
    ;;

  browser-gate)
    # The browser gate (`e2e and browser and gate`). No node carries all three markers
    # yet: pytest then exits 5 (nothing collected), which is this lane's pass, and the
    # lane says so. Any other code, a failure included, fails the lane.
    result_name=browser-gate
    trap describe EXIT
    scripts/run_bounded.sh 300 "venv build" -- ci/jenkins-venv.sh
    mkdir -p .playwright
    printf %s '{"browser":{"launchOptions":{"args":["--no-sandbox"]}}}' > .playwright/cli.config.json
    command -v playwright-cli
    google-chrome --version
    report_cpu
    status=0
    scripts/run_bounded.sh 600 "browser gate" -- .venv/bin/python -m pytest -q -m "e2e and browser and gate" --max-worker-restart=2 --timeout=120 --durations=15 --alluredir=allure-results-browser-gate --junitxml=junit-browser-gate.xml || status=$?
    if [ "$status" -eq 5 ]; then
      echo "browser gate: no collected node carries e2e, browser and gate; nothing to run"
      status=0
    fi
    # The engine-client proof of the OpenAI Responses shape: ralphd.harness.codex over the real
    # codex CLI this lane's image carries, against mockmodel (no credential, no model service).
    # RALPHD_REQUIRE_CODEX turns a missing executable into a failure, and junit_require refuses
    # a skipped node, so the lane cannot go green on a skip.
    proof=tests/component/engine/test_mockmodel_shapes.py
    command -v codex
    codex --version
    proof_status=0
    RALPHD_REQUIRE_CODEX=1 scripts/run_bounded.sh 600 "responses client proof" -- .venv/bin/python -m pytest -q "$proof" --max-worker-restart=2 --timeout=120 --durations=15 --alluredir=allure-results-client-proof --junitxml=junit-client-proof.xml || proof_status=$?
    if [ "$proof_status" -ne 0 ]; then
      status=1
    fi
    .venv/bin/python ci/junit_require.py junit-client-proof.xml "$proof" || status=1
    exit "$status"
    ;;

  arm64-worker)
    # The full matrix's arm64 worker (ci/jenkins-arm64-worker.sh): the L2 stack's worker registers
    # with the controller and finishes a stub job on this agent's daemon, which must be arm64.
    result_name=arm64-worker
    trap 'describe; docker image rm -f "ralphd:test-${RALPHD_RUN_ID}" "ralphd:test-${RALPHD_RUN_ID}-base" "ralphd:test-${RALPHD_RUN_ID}-job" >/dev/null 2>&1 || true' EXIT
    : "${RALPHD_RUN_ID:?the arm64 worker lane tags its images with RALPHD_RUN_ID}"
    : "${RALPHD_EXPECT_ARCH:?the arm64 worker lane names the architecture it expects}"
    scripts/run_bounded.sh 600 "venv build" -- ci/jenkins-venv.sh
    report_cpu
    docker version --format 'docker client={{.Client.Version}} server={{.Server.Version}}'
    scripts/run_bounded.sh 1800 "arm64 worker" -- .venv/bin/python -m pytest -q tests/e2e/test_l2_arm64_worker_docker.py --max-worker-restart=2 --timeout=120 --durations=15 --alluredir=allure-results-arm64-worker --junitxml=junit-arm64-worker.xml
    # An exit status of 0 is not proof the worker ran (a collect-only or all-skipped run exits 0):
    # every test of the module must have run and passed in the lane's JUnit XML.
    .venv/bin/python ci/junit_require.py junit-arm64-worker.xml tests/e2e/test_l2_arm64_worker_docker.py
    ;;

  extended)
    # One shard of the full matrix's extended plan (ci/extended-plan.json, ci/extended_plan.py
    # --shard): the e2e and browser nodes the gate does not run, whole modules. Like a gate shard,
    # its results and coverage file carry its id, so shards run on different nodes never write the
    # same name. A docker shard tags its images ralphd:test-<RALPHD_RUN_ID> (per shard, set by the
    # Jenkinsfile; -job is the job image its modules build on the prebuilt base,
    # RALPHD_TEST_JOB_BASE) and removes them on exit; a browser shard writes the playwright config and
    # checks the toolchain the image carries (ci/browser/Dockerfile). One pytest process, no xdist:
    # these tests hold a stack or a browser each.
    id=${2:?"usage: ci/jenkins-tier.sh extended <shard id>"}
    result_name=$id
    trap describe EXIT
    spec=$(python3 ci/extended_plan.py --shard "$id")
    mapfile -t spec_lines <<<"$spec"
    marker=${spec_lines[0]#marker=}
    docker_shard=${spec_lines[1]#docker=}
    modules=("${spec_lines[@]:2}")
    browser_shard=false
    case "$marker" in browser|"browser "*) browser_shard=true ;; esac
    echo "extended shard $id: -m \"$marker\", ${#modules[@]} modules, docker host: $docker_shard, browser: $browser_shard"
    if [ "$docker_shard" = true ]; then
      : "${RALPHD_RUN_ID:?a docker shard tags its images with RALPHD_RUN_ID}"
      trap 'describe; docker image rm -f "ralphd:test-${RALPHD_RUN_ID}" "ralphd:test-${RALPHD_RUN_ID}-base" "ralphd:test-${RALPHD_RUN_ID}-job" >/dev/null 2>&1 || true' EXIT
    fi
    scripts/run_bounded.sh 600 "venv build" -- ci/jenkins-venv.sh
    export PATH="$PWD/.venv/bin:$PATH"
    python -V
    report_cpu
    echo "mem: $(free -m | awk '/^Mem/{print $2}') MB"
    if [ "$docker_shard" = true ]; then
      docker version --format 'docker client={{.Client.Version}} server={{.Server.Version}}'
    fi
    if [ "$browser_shard" = true ]; then
      # Chrome cannot use its sandbox in an unprivileged container.
      mkdir -p .playwright
      printf %s '{"browser":{"launchOptions":{"args":["--no-sandbox"]}}}' > .playwright/cli.config.json
      cat .playwright/cli.config.json; echo
      command -v playwright-cli
      playwright-cli --version
      command -v google-chrome
      google-chrome --version
      echo "PLAYWRIGHT_BROWSERS_PATH=${PLAYWRIGHT_BROWSERS_PATH:-<unset>}"
    fi
    export COVERAGE_FILE="$PWD/.coverage.$id" COVERAGE_CORE=sysmon
    scripts/run_bounded.sh 2400 "extended shard $id" -- python -m pytest -q -m "$marker" --max-worker-restart=2 --timeout=120 --durations=15 --alluredir="allure-results-$id" --junitxml="junit-$id.xml" --cov=ralphd --cov-config=ci/coveragerc --cov-report= "${modules[@]}"
    ;;

  *)
    echo "ci/jenkins-tier.sh: unknown tier $tier" >&2
    exit 2
    ;;
esac
