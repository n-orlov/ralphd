#!/bin/sh
# ci/jenkins-reap.sh -- hand the whole Jenkins workspace back to the agent's
# account. The docker tier's sibling containers and the lane containers
# write as root or as uid 1000 into it (and tests make directories unreadable
# on purpose); without this, `git clean` and Jenkins' own workspace cleanup
# cannot remove what they left: it chowns the tree and makes it owner-accessible. Root inside a
# throwaway container is the only identity that can, so this runs one, from
# the same pinned image the fast lane uses. Also removes any container this
# build (BUILD_TAG) or its docker tier (RALPHD_RUN_ID) left running, except one
# labelled ralphd.reap=no.
#
# POSIX sh (no bash): the agent offers docker, git and a POSIX sh, nothing else (docs/ci.md).
set -eu

ws=${WORKSPACE:-$PWD}
image=${PY_IMAGE:?"PY_IMAGE (the pinned python image) is not set"}

for label in ${BUILD_TAG:+"ralphd.ci=$BUILD_TAG"} ${RALPHD_RUN_ID:+"ralphd.run=$RALPHD_RUN_ID"}; do
  listing=$(docker ps -a --filter "label=$label" --format '{{.ID}} {{.Label "ralphd.reap"}}')
  ids=$(printf '%s\n' "$listing" | awk 'NF && $2 != "no" { print $1 }')
  if [ -n "$ids" ]; then
    echo "removing containers labelled $label"
    # shellcheck disable=SC2086
    docker rm -f $ids >/dev/null || echo "could not remove every container labelled $label" >&2
  fi
done

docker run --rm --user 0:0 -v "$ws:/reap" "$image" \
  sh -c 'chown -R "$0:$1" /reap && chmod -R u+rwX /reap' "$(id -u)" "$(id -g)"
