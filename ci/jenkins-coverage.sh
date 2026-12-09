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
# Runs through ci/jenkins-step.sh, the shared wrapper of the controller's steps: a throwaway
# container of <image> (a python with venv) as the lane uid and gid 1000:1000, never the agent's
# own account, with the wheelhouse mounted read-only, in the controller's checkout, so the sources
# the data files name (relative to each shard's checkout, ci/coveragerc) are the build's own. The
# script makes coverage/ writable for that uid, and the wrapper's umask 0 leaves what the
# container writes deletable by the agent. With no data file there is nothing to combine, and the
# step says so and succeeds. A data file that does not combine fails it. The coverage package
# comes from the wheelhouse ($WHEELHOUSE, ci/jenkins-wheelhouse.sh locate), never an index.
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
for f in .lanes/*/src/.coverage.*; do
  [ -f "$f" ] || continue
  cp "$f" "coverage/${f##*/}"
  count=$((count + 1))
done
if [ "$count" -eq 0 ]; then
  echo "coverage: no shard left a coverage data file"
  exit 0
fi
echo "coverage: combining $count per-shard data files"

# the lane uid reads the copies and writes the combined file and the reports next to them
chmod a+rwx coverage
chmod a+r coverage/.coverage.*
"$here/ci/jenkins-step.sh" coverage "$image" -- sh -euc '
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
'
