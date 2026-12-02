#!/usr/bin/env bash
# ci/jenkins-coverage.sh <image> -- the controller's coverage step: combine the per-shard
# coverage data files the gate's shards stashed (.lanes/<shard id>/src/.coverage.<shard id>,
# one file per shard, ci/jenkins-tier.sh shard) into one data file and one report.
#
#   coverage/.coverage   the combined data file
#   coverage/report.txt  `coverage report`, which the build archives
#   coverage/coverage.xml
#
# Runs in a throwaway container of <image> (a python with venv) as the agent's own uid, in the
# controller's checkout, so the sources the data files name (relative to each shard's checkout,
# ci/coveragerc) are the build's own. With no data file there is nothing to combine, and the
# step says so and succeeds. A data file that does not combine fails it. The coverage package
# comes from the wheelhouse ($WHEELHOUSE, ci/jenkins-wheelhouse.sh locate), never an index.
set -euo pipefail

image=${1:?"usage: ci/jenkins-coverage.sh <image>"}
ws=${WORKSPACE:-$PWD}
: "${WHEELHOUSE:?the wheelhouse the controller installs coverage from}"

shopt -s nullglob
files=(.lanes/*/src/.coverage.*)
rm -rf coverage
mkdir -p coverage
if [ "${#files[@]}" -eq 0 ]; then
  echo "coverage: no shard left a coverage data file"
  exit 0
fi
for f in "${files[@]}"; do
  cp "$f" "coverage/$(basename "$f")"
done
echo "coverage: combining ${#files[@]} per-shard data files"

docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -v "$ws:/w" -v "$WHEELHOUSE:$WHEELHOUSE:ro" \
  -e WHEELHOUSE -w /w "$image" bash -euo pipefail -c '
  python -m venv /tmp/covenv
  /tmp/covenv/bin/python -m pip install --quiet --no-index --find-links "$WHEELHOUSE" "coverage>=7.4"
  cd coverage
  /tmp/covenv/bin/coverage combine --keep --rcfile=../ci/coveragerc .coverage.*
  cd ..
  export COVERAGE_FILE=coverage/.coverage
  /tmp/covenv/bin/coverage report --rcfile=ci/coveragerc > coverage/report.txt
  /tmp/covenv/bin/coverage xml --rcfile=ci/coveragerc -o coverage/coverage.xml
  tail -n 3 coverage/report.txt
'
