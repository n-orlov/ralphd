#!/bin/sh
# ci/jenkins-plan.sh <image> -- print the gate's stage list: one tab-separated line per shard
# (ci/shard_plan.py --emit: id, selection, label parameter, needs a docker host, recorded
# seconds), cut from the checked-in plan and this build's SHARD_TARGET_SECONDS and SHARD_COUNT.
# The plan script is stdlib only and needs no collection, so it runs through ci/jenkins-step.sh in
# a throwaway container of <image> as the lane uid: the agent needs no python of its own, only
# docker and a POSIX sh (docs/ci.md "The agent contract").
set -eu

image=${1:?"usage: ci/jenkins-plan.sh <image>"}
ws=${WORKSPACE:-$PWD}
cd "$ws"
ci/jenkins-step.sh plan "$image" \
  -e SHARD_TARGET_SECONDS="${SHARD_TARGET_SECONDS:-}" -e SHARD_COUNT="${SHARD_COUNT:-}" -- \
  python ci/shard_plan.py --emit
