#!/bin/sh
# ci/jenkins-plan.sh <image> [extended] -- print the gate's stage list: one tab-separated line per shard
# (ci/shard_plan.py --emit: id, selection, label parameter, needs a docker host, recorded
# seconds, class), cut from the checked-in plan and this build's SHARD_TARGET_SECONDS and SHARD_COUNT.
# The plan script is stdlib only and needs no collection, so it runs through ci/jenkins-step.sh in
# a throwaway container of <image> as the lane uid: the agent needs no python of its own, only
# docker and a POSIX sh (docs/ci.md "The agent contract").
#
# With `extended` it prints the full matrix's extended shards instead (ci/extended_plan.py --emit,
# ci/extended-plan.json: id, selection, label parameter, docker, seconds, l2, image, cpus, memory,
# shm or `-`, pids, minutes, placement, io, class), the complement of the gate's shards.
set -eu

image=${1:?"usage: ci/jenkins-plan.sh <image> [extended]"}
which=${2:-gate}
ws=${WORKSPACE:-$PWD}
cd "$ws"
case "$which" in
  gate)
    ci/jenkins-step.sh plan "$image" \
      -e SHARD_TARGET_SECONDS="${SHARD_TARGET_SECONDS:-}" -e SHARD_COUNT="${SHARD_COUNT:-}" -- \
      python ci/shard_plan.py --emit
    ;;
  extended)
    ci/jenkins-step.sh plan-extended "$image" -- python ci/extended_plan.py --emit
    ;;
  *)
    echo "usage: ci/jenkins-plan.sh <image> [extended]" >&2
    exit 2
    ;;
esac
