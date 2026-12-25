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
#     either label afterwards is one it could not remove. A container labelled ralphd.reap=no is left, here and
#     among the earlier builds' containers below, and is not one it could not remove;
#   * every docker volume carrying either label, listed again afterwards in the same way;
#   * the lane workspace .lanes/mutation-<id> (the lane's checkout, its venv, the mutant tree and every
#     __pycache__ the runs compiled into it), the unstashed trees (mutation-prep), the result copy
#     (mutation-shards) and the tries' logs and exit status (.tries), then .lanes when it is empty;
#   * with MUTATION_BUILD_TAG (the build's own BUILD_TAG), every lane container an earlier build of this job
#     left on the node (ci/jenkins-lane.sh names it ralphd-ci-<that build's tag>-...): a build Jenkins killed
#     outright runs no cleanup of its own, and this build's labels never match that build's containers. The
#     job runs one build at a time (disableConcurrentBuilds), so a container of another build number is no
#     running build's;
#   * every other .lanes/mutation-* in this job's workspaces on the node (this one and its @<n> siblings):
#     a build Jenkins killed outright leaves its lanes in whatever allocation it had, and the job's other
#     stages and builds never return to that allocation to remove them. One shard runs on a node at a time and
#     every node block removes its own workspace, so such a lane belongs to no running stage; a lane that a
#     running container still mounts (or that docker cannot tell about) is kept all the same and named. A lane
#     the agent's account cannot remove (a killed lane wrote it as root or uid 1000) is handed back by a root
#     container of PY_IMAGE first, as ci/jenkins-reap.sh does for the workspace.
# Then it prints one line: the shard, the node, the free space of the workspace's file system and every
# .lanes/mutation-* still left in this job's workspaces on the node, or `none`, then the earlier builds'
# containers and lanes it removed, if any. Whatever it cannot remove it names on that line. It always exits
# 0: a cleanup never fails a build.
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
  if ! listing=$(docker ps -a --filter "label=$label" --format '{{.ID}} {{.Label "ralphd.reap"}}' 2>/dev/null) ||
    [ -n "$(printf '%s\n' "$listing" | awk 'NF && $2 != "no"')" ]; then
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

# An earlier build's lane containers: the name ci/jenkins-lane.sh gives them starts with ralphd-ci- and that
# build's tag, which is this build's tag with another number.
removed=""
own=$(printf '%s' "${MUTATION_BUILD_TAG:-}" | tr -c 'A-Za-z0-9_.-' '-')
number=${own##*-}
job=${own%-*}
case $number in
  '' | *[!0-9]*) job="" ;;  # no build tag ending in a build number: nothing to tell an earlier build by
esac
if [ -n "$job" ]; then
  if ! listing=$(docker ps -a --filter "name=ralphd-ci-$job-" --format '{{.Names}} {{.Label "ralphd.reap"}}' \
    2>/dev/null); then
    kept="$kept containers(earlier builds)"
    listing=""
  fi
  names=$(printf '%s\n' "$listing" | awk 'NF && $2 != "no" { print $1 }')
  for name in $names; do
    rest=${name#"ralphd-ci-$job-"}
    [ "$rest" != "$name" ] || continue
    built=${rest%%-*}
    case $built in
      '' | *[!0-9]* | "$number") continue ;;
    esac
    [ "$rest" != "$built" ] || continue
    docker rm -f "$name" >/dev/null 2>&1 || true
    if still=$(docker ps -aq --filter "name=^$name\$" 2>/dev/null) && [ -z "$still" ]; then
      removed="$removed $name"
    else
      kept="$kept container($name)"
    fi
  done
fi

free=$(df -Pk "$ws" 2>/dev/null | awk 'NR == 2 { printf "%.1fG", $4 / 1048576 }')
# this job's workspace without the @<n> Jenkins gives a second one (an @ only in the last component)
case ${ws##*/} in
  *@*) base=${ws%@*} ;;
  *) base=$ws ;;
esac
left=""
swept=""
for found in "$base"/.lanes/mutation-* "$base"@*/.lanes/mutation-*; do
  [ -e "$found" ] || continue
  # a lane mounted by a running container is some running lane's (or docker cannot tell): kept, and named
  if ! users=$(docker ps -q --filter "volume=$found" 2>/dev/null) || [ -n "$users" ]; then
    left="$left $found"
    continue
  fi
  rm -rf "$found" 2>/dev/null || true
  if [ -e "$found" ] && [ -n "${PY_IMAGE:-}" ]; then
    docker run --rm --user 0:0 -v "$found:/reap" "$PY_IMAGE" \
      sh -c 'chown -R "$0:$1" /reap && chmod -R u+rwX /reap' "$(id -u)" "$(id -g)" >/dev/null 2>&1 || true
    rm -rf "$found" 2>/dev/null || true
  fi
  if [ -e "$found" ]; then
    left="$left $found"
  else
    swept="$swept $found"
    lanes=${found%/*}
    [ -n "$(ls -A "$lanes" 2>/dev/null)" ] || rmdir "$lanes" 2>/dev/null || true
  fi
done
line="ralphd shard cleanup: $id on ${NODE_NAME:-this node}: ${free:-unknown} free on the workspace's file system; left: ${left# }"
[ -n "$left" ] || line="${line}none"
[ -z "$removed" ] || line="$line; removed earlier builds' containers:$removed"
[ -z "$swept" ] || line="$line; removed earlier lanes:$swept"
[ -z "$kept" ] || line="$line; could not remove:$kept"
echo "$line"
exit 0
