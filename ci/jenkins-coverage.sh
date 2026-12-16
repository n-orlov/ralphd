#!/bin/sh
# ci/jenkins-coverage.sh <image> -- the controller's coverage step: combine the per-shard
# coverage data files the gate's shards stashed (.lanes/<shard id>/src/.coverage.<shard id>,
# one file per shard, ci/jenkins-tier.sh shard) into one data file and one report.
#
#   coverage/.coverage   the combined data file
#   coverage/report.txt  `coverage report`, which the build archives
#   coverage/coverage.xml
#   coverage/areas.json  line and branch coverage per source area (ci/coverage_areas.py), the
#                        areas of tests/data/layers/area-table.json, longest prefix first
#
# It then checks the areas against the rise-only floor (ci/coverage_floor.py check, ci/coverage-floor.json):
# a measurement more than 0.1 pp below its floor, or a floor file that lowers a number against
# origin/main's copy (fetched here, written to coverage/base-floor.json), fails the step. A build
# limited by ONLY_STAGES (one that names a stage; a selector of separators only is a full gate, as
# in the Jenkinsfile) skips the measurement and says so; the comparison with origin/main's copy
# runs either way. A build that is not limited and has no shard data fails the step (the check names
# the missing measurement), in a container that runs only the check.
# An EXTENDED build's step ends with the computed risky check (ci/risky_computed.py): the gate shards'
# data and the extended shards' (`-ext-` in the shard id) are combined apart, and a source file
# whose union-covered lines mostly ran in the extended data alone, and that ci/risky-paths does not
# list, fails the step. It is skipped, saying so, for a build without extended data or with ONLY_STAGES.
#
# Runs through ci/jenkins-step.sh, the shared wrapper of the controller's steps: a throwaway
# container of <image> (a python with venv) as the lane uid and gid 1000:1000, never the agent's
# own account, with the wheelhouse mounted read-only, in the controller's checkout, so the sources
# the data files name (relative to each shard's checkout, ci/coveragerc) are the build's own. The
# script makes coverage/ writable for that uid, and the wrapper's umask 0 leaves what the
# container writes deletable by the agent. With no data file there is nothing to combine: the step
# says so and runs only the floor check, which still compares the floor file with the base and
# fails a full gate for the missing measurement (ONLY_STAGES skips it, saying so). A data file that
# does not combine fails it. The coverage package comes from the wheelhouse ($WHEELHOUSE, ci/jenkins-wheelhouse.sh locate), never an index.
#
# POSIX sh (no bash): the agent offers docker, git and a POSIX sh, nothing else (docs/ci.md).
set -eu

image=${1:?"usage: ci/jenkins-coverage.sh <image>"}
ws=${WORKSPACE:-$PWD}
here=$(cd "$(dirname "$0")/.." && pwd)
cd "$ws"
: "${WHEELHOUSE:?the wheelhouse the controller installs coverage from}"

rm -rf coverage
mkdir -p coverage
count=0
mkdir -p coverage/gate coverage/extended
for f in .lanes/*/src/.coverage.*; do
  [ -f "$f" ] || continue
  cp "$f" "coverage/${f##*/}"
  # The same copy, apart, for the computed risky check: `coverage report` and `coverage xml`
  # combine the data files next to the combined file themselves and delete them, so the split is
  # made here, before any coverage command runs.
  case "${f##*/}" in
    .coverage.*-ext-*) cp "$f" "coverage/extended/${f##*/}" ;;
    *) cp "$f" "coverage/gate/${f##*/}" ;;
  esac
  count=$((count + 1))
done

# The floor file of origin/main is the base the floor may only rise from. A branch build's checkout
# fetches only its own branch, so main is fetched afresh (ci/jenkins-lane.sh does the same); with no
# origin/main, or none that carries a floor file, the check compares nothing and says so. This runs
# whether or not any shard left data: a floor file that lowers a number fails the build either way.
if ! git fetch --quiet --no-tags origin +refs/heads/main:refs/remotes/origin/main; then
  echo "coverage floor: could not fetch main from origin; the floor file is not compared with it"
fi
if git show refs/remotes/origin/main:ci/coverage-floor.json > coverage/base-floor.json 2>/dev/null; then
  echo "coverage floor: base is ci/coverage-floor.json of origin/main"
else
  rm -f coverage/base-floor.json
  echo "coverage floor: origin/main has no ci/coverage-floor.json"
fi

# the lane uid reads the copies and writes the combined file and the reports next to them
chmod a+rwx coverage
chmod a+rwx coverage/gate coverage/extended
chmod a+r coverage/.coverage.* coverage/gate/.coverage.* coverage/extended/.coverage.* coverage/base-floor.json 2>/dev/null || true

if [ "$count" -eq 0 ]; then
  # Nothing to combine and no coverage/areas.json: the check compares the floor file with the base
  # and fails a full gate for the missing measurement; an ONLY_STAGES build skips it, saying so.
  # ci/coverage_floor.py needs only the image's python.
  echo "coverage: no shard left a coverage data file"
  "$here/ci/jenkins-step.sh" coverage-floor "$image" -e ONLY_STAGES -- sh -euc '
    python ci/coverage_floor.py check --areas coverage/areas.json --floor ci/coverage-floor.json --base coverage/base-floor.json --only-stages "${ONLY_STAGES:-}"
  '
  exit 0
fi
echo "coverage: combining $count per-shard data files"

"$here/ci/jenkins-step.sh" coverage "$image" -e ONLY_STAGES -- sh -euc '
  python -m venv /tmp/covenv
  /tmp/covenv/bin/python -m pip install --quiet --no-index --find-links "$WHEELHOUSE" "coverage>=7.4"
  cd coverage
  /tmp/covenv/bin/coverage combine --keep --rcfile=../ci/coveragerc .coverage.*
  cd ..
  export COVERAGE_FILE=coverage/.coverage
  /tmp/covenv/bin/coverage report --rcfile=ci/coveragerc > coverage/report.txt
  /tmp/covenv/bin/coverage xml --rcfile=ci/coveragerc -o coverage/coverage.xml
  /tmp/covenv/bin/python ci/coverage_areas.py --data coverage/.coverage --rcfile ci/coveragerc --out coverage/areas.json
  tail -n 3 coverage/report.txt
  status=0
  /tmp/covenv/bin/python ci/coverage_floor.py check --areas coverage/areas.json --floor ci/coverage-floor.json --base coverage/base-floor.json --only-stages "${ONLY_STAGES:-}" || status=1
  # The computed risky category: the gate shards and the extended shards (`-ext-` in the id) are
  # combined apart, and a file mostly covered by the extended data alone must be in ci/risky-paths.
  # Skipped, saying so, for a build with no extended data or one limited by ONLY_STAGES.
  ext=$(ls coverage/extended/.coverage.* 2>/dev/null | wc -l)
  echo "risky-computed: $(ls -A coverage/gate coverage/extended 2>/dev/null | grep -c "^.coverage\.") shard data files, $ext of them extended shards"
  # Limited or not is decided by the floor check, which reads ONLY_STAGES as the Jenkinsfile does
  # (splitWords): a selector of separators only names no stage, so the build ran the full gate and is checked.
  if /tmp/covenv/bin/python ci/coverage_floor.py stages --only-stages "${ONLY_STAGES:-}" >/dev/null; then
    echo "risky-computed: skipped, the build ran only some stages (ONLY_STAGES)"
  elif [ "$ext" -eq 0 ]; then
    echo "risky-computed: skipped, no extended shard left a coverage data file (not an EXTENDED build)"
  elif ! ls coverage/gate/.coverage.* >/dev/null 2>&1; then
    echo "risky-computed: no gate shard left a coverage data file, so the lines the gate ran are unknown"
    status=1
  else
    (cd coverage/gate && COVERAGE_FILE=.coverage /tmp/covenv/bin/coverage combine --keep --rcfile=../../ci/coveragerc .coverage.*) &&
      (cd coverage/extended && COVERAGE_FILE=.coverage /tmp/covenv/bin/coverage combine --keep --rcfile=../../ci/coveragerc .coverage.*) &&
      /tmp/covenv/bin/python ci/risky_computed.py --gate coverage/gate/.coverage --extended coverage/extended/.coverage || status=1
  fi
  exit $status
'
