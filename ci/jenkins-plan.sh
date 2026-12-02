#!/usr/bin/env bash
# ci/jenkins-plan.sh <image> -- print the gate's stage list: one tab-separated line per shard
# (ci/shard_plan.py --emit: id, selection, label parameter, needs a docker host, recorded
# seconds), cut from the checked-in plan and this build's SHARD_TARGET_SECONDS and SHARD_COUNT.
# Runs in a throwaway container of <image> as the agent's uid: the plan script is stdlib only
# and needs no collection, so the agent needs no python of its own.
set -euo pipefail

image=${1:?"usage: ci/jenkins-plan.sh <image>"}
ws=${WORKSPACE:-$PWD}
docker run --rm --user "$(id -u):$(id -g)" -v "$ws:/w" -w /w \
  -e SHARD_TARGET_SECONDS="${SHARD_TARGET_SECONDS:-}" -e SHARD_COUNT="${SHARD_COUNT:-}" \
  "$image" python ci/shard_plan.py --emit
