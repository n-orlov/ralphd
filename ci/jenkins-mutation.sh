#!/usr/bin/env bash
# ci/jenkins-mutation.sh prepare | shard <area> <start> <count> <id> -- the two steps of the mutation
# pipeline (ci/mutation.Jenkinsfile, docs/ci.md "The mutation job") that run inside a lane container
# (ci/jenkins-lane.sh): the lane's own checkout of the commit, its venv made offline from the
# wheelhouse (ci/jenkins-venv.sh), as uid 1000. They read their settings from the environment the
# Jenkinsfile passes into the container:
#
#   MUTATION_AREAS, MUTATION_MODE (sample|diff), MUTATION_SEED, MUTATION_BASE (a commit, already
#   resolved by the Jenkinsfile), MUTATION_SHARD_MINUTES            prepare
#   MUTATION_SLOWEST_NODE_FACTOR  (optional, default 1) the slowest prepare
#   node's factor the planner charges every shard at
#   MUTATION_BEFORE_SHA  (optional) the commit of the BEFORE build  prepare
#   MUTATION_BEFORE_DIR  (with it) that build's archived mutation/  prepare
#   MUTATION_INPUT   the directory holding the prepared area trees  shard
#
#   prepare  Generates every area's mutants (`ci/mutation.py generate`, a sample or the changed
#            functions), makes each area's tree runnable with one test map (one coverage run over the
#            unit and component layers, shared by every area: `ci/mutation.py map`; with
#            MUTATION_BEFORE_SHA set, every area's manifest holds exactly the before build's mutant ids
#            and, in full, the mutants of the functions changed since that commit: `generate --before
#            <area file> --changed-since`) and packs the
#            mutants into shards (`ci/mutation.py plan`). Leaves mutation/<area>/ (the tree and its
#            manifest) and mutation/plan.json and mutation/plan.lines (one tab-separated line per shard: id, area,
#            start, count, expected seconds, peak disk in GB, which the Jenkinsfile reads and the log shows).
#   shard    Copies the prepared tree of <area> from $MUTATION_INPUT and runs mutants start .. start +
#            count of it (`ci/mutation.py shard`), leaving the result at mutation/shards/<id>.json.
#            Everything the shard writes is under its scratch (ms-<hash> in the system's temp dir), which the shard bounds and
#            removes (ci/mutation.py, docs/ci.md "The mutation job"). It exits 75 when the node stalled
#            on memory or its disk ran out (`disk budget exceeded`, or `no space left on device`: an
#            infrastructure failure the pipeline retries on another node), 3 when its clean pass failed on
#            test cases of its own (a test failure: the pipeline classifies it from the pass's junit and does not
#            run it again) and 2 when the request is refused.
set -euo pipefail

step=${1:?"usage: ci/jenkins-mutation.sh prepare | shard <area> <start> <count> <id>"}
shift
export PYTHONDONTWRITEBYTECODE=1
# The tests start the product's own console scripts (ralphd-engine, ralphctl) by name, as the gate's
# tier script does: without the venv's bin first on PATH a test waits for an engine that never starts
# until the per-test bound kills its pytest worker, which ends the whole coverage run.
export PATH="$PWD/.venv/bin:$PATH"

case "$step" in
  prepare)
    : "${MUTATION_AREAS:?}" "${MUTATION_MODE:?}" "${MUTATION_SHARD_MINUTES:?}"
    scripts/run_bounded.sh 300 "venv build" -- ci/jenkins-venv.sh >&2
    py=.venv/bin/python
    # what the node had before, and what is left when the step ends (a full disk or memory shows here)
    resources() { { echo "node resources ($1):"; df -h . /tmp; free -m; } >&2 || true; }
    resources "before"
    trap 'resources "after"' EXIT
    jobs=$(nproc)
    [ "$jobs" -le 8 ] || jobs=8
    mkdir -p mutation
    IFS=',' read -r -a areas <<<"$MUTATION_AREAS"
    if [ "$MUTATION_MODE" = diff ]; then
      selection=(--diff "${MUTATION_BASE:?MODE=diff has no BASE}")
    else
      selection=(--sample "${MUTATION_SEED:?MODE=sample has no SEED}")
    fi
    first=""
    for area in "${areas[@]}"; do
      paired=()
      if [ -n "${MUTATION_BEFORE_SHA:-}" ]; then
        paired=(--before "${MUTATION_BEFORE_DIR:?BEFORE has no fetched files}/$area.json" \
                --changed-since "$MUTATION_BEFORE_SHA")
      fi
      "$py" ci/mutation.py generate --area "$area" "${selection[@]}" "${paired[@]}" --out "mutation/$area" >&2
      count=$("$py" -c 'import json, sys; print(len(json.load(open(sys.argv[1]))["mutants"]))' \
        "mutation/$area/manifest.json")
      if [ "$count" -eq 0 ]; then
        echo "$area: no mutants to run" >&2
        continue
      fi
      # One coverage run serves every area: the first map makes the data and the junit of the run, the
      # others read them.
      if [ -z "$first" ]; then
        first=$area
      else
        cp "mutation/$first/junit.xml" "mutation/$area/junit.xml"
      fi
      "$py" ci/mutation.py map --area "$area" --out "mutation/$area" --jobs "$jobs" \
        --coverage-data mutation/coverage.data >&2
    done
    rm -f mutation/coverage.data
    "$py" ci/mutation.py plan --areas "$MUTATION_AREAS" --manifests mutation \
      --shard-minutes "$MUTATION_SHARD_MINUTES" --slowest-node-factor "${MUTATION_SLOWEST_NODE_FACTOR:-1}" \
      --out mutation/plan.json --lines >mutation/plan.lines
    echo "shards:"
    cat mutation/plan.lines
    ;;

  shard)
    area=${1:?"usage: ci/jenkins-mutation.sh shard <area> <start> <count> <id>"}
    start=${2:?}
    count=${3:?}
    id=${4:?}
    : "${MUTATION_INPUT:?}"
    scripts/run_bounded.sh 300 "venv build" -- ci/jenkins-venv.sh
    mkdir -p mutation/shards
    cp -R "$MUTATION_INPUT/$area" "mutation/$area"
    exec .venv/bin/python ci/mutation.py shard --out "mutation/$area" --start "$start" \
      --count "$count" --result "mutation/shards/$id.json"
    ;;

  *)
    echo "ci/jenkins-mutation.sh: unknown step '$step'" >&2
    exit 2
    ;;
esac
