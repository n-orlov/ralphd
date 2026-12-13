#!/bin/sh
# ci/jenkins-shard-clean.sh <shard id> -- what one try of a mutation shard leaves on its node, removed
# (ci/mutation.Jenkinsfile cleanShard; docs/ci.md "The mutation job"). The Jenkinsfile runs it on the
# shard's node after every try, however the try ended: after the shard's result is stashed, after a failed
# try's log was classified, after a timeout, an abort or a failed checkout. It runs from Prepare's stash of it
# (the reaper beside it, in the same directory), in the job workspace, with BUILD_TAG and RALPHD_RUN_ID set to
# the shard lane's own (as ci/jenkins-lane.sh labelled its container) and PY_IMAGE.
#
# It removes, in order:
#   * the lane's containers and those of its docker tier (ci/jenkins-reap.sh, by the lane's labels), which
#     takes the shard's scratch with them (ms-* in the container's own temp directory), and hands the
#     workspace back to the agent's account (the lane wrote it as uid 1000); a container still listed under
#     either label afterwards is one it could not remove;
#   * every docker volume carrying either label, listed again afterwards in the same way;
#   * the lane workspace .lanes/mutation-<id> (the lane's checkout, its venv, the mutant tree and every
#     __pycache__ the runs compiled into it), the unstashed trees (mutation-prep), the result copy
#     (mutation-shards) and the tries' logs and exit status (.tries), then .lanes when it is empty.
# Then it prints one line: the shard, the node, the free space of the workspace's file system and every
# .lanes/mutation-* still left in this job's workspaces on the node (this one and its @<n> siblings), or
# `none`. Whatever it cannot remove it names on that line. It always exits 0: a cleanup never fails a build.
#
# POSIX sh (no bash): the agent offers docker, git and a POSIX sh, nothing else (docs/ci.md).
set -u

id=${1:?"usage: ci/jenkins-shard-clean.sh <shard id>"}
ws=${WORKSPACE:-$PWD}
lane="mutation-$id"
kept=""

if ! sh "$(dirname "$0")/jenkins-reap.sh" >/dev/null 2>&1; then
  kept="$kept ownership"
fi
# Whatever docker answered while removing, each label is asked again: a container or a volume still listed
# under it (or a docker that cannot list) is named on the line.
for label in ${BUILD_TAG:+"ralphd.ci=$BUILD_TAG"} ${RALPHD_RUN_ID:+"ralphd.run=$RALPHD_RUN_ID"}; do
  if ! ids=$(docker ps -aq --filter "label=$label" 2>/dev/null) || [ -n "$ids" ]; then
    kept="$kept containers($label)"
  fi
  if vols=$(docker volume ls -q --filter "label=$label" 2>/dev/null) && [ -n "$vols" ]; then
    # shellcheck disable=SC2086
    docker volume rm -f $vols >/dev/null 2>&1 || true
  fi
  if ! vols=$(docker volume ls -q --filter "label=$label" 2>/dev/null) || [ -n "$vols" ]; then
    kept="$kept volumes($label)"
  fi
done

for path in ".lanes/$lane" mutation-prep mutation-shards .tries; do
  rm -rf "${ws:?}/$path" 2>/dev/null || true
  [ ! -e "$ws/$path" ] || kept="$kept $path"
done
if [ -d "$ws/.lanes" ] && [ -z "$(ls -A "$ws/.lanes" 2>/dev/null)" ]; then
  rm -rf "${ws:?}/.lanes" 2>/dev/null || true
fi

free=$(df -Pk "$ws" 2>/dev/null | awk 'NR == 2 { printf "%.1fG", $4 / 1048576 }')
# this job's workspace without the @<n> Jenkins gives a second one (an @ only in the last component)
case ${ws##*/} in
  *@*) base=${ws%@*} ;;
  *) base=$ws ;;
esac
left=""
for found in "$base"/.lanes/mutation-* "$base"@*/.lanes/mutation-*; do
  [ -e "$found" ] || continue
  left="$left $found"
done
line="ralphd shard cleanup: $id on ${NODE_NAME:-this node}: ${free:-unknown} free on the workspace's file system; left: ${left# }"
[ -n "$left" ] || line="${line}none"
[ -z "$kept" ] || line="$line; could not remove:$kept"
echo "$line"
exit 0
