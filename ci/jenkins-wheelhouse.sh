#!/usr/bin/env bash
# ci/jenkins-wheelhouse.sh lock|build|stage|locate -- the CI wheelhouse on an agent (ci/wheelhouse.py,
# docs/ci.md "The wheelhouse").
#
#   lock    Prepare: print the dependency-lock hash of this checkout (WHEELHOUSE_LOCK).
#   build   Prepare: build the wheelhouse for this commit's dependency-lock hash and this
#           machine's architecture under $WHEELHOUSE_DIR, in a throwaway container of $PY_IMAGE
#           (the one step that reaches an index). A complete one is reused. Prints its path.
#   stage   Prepare: copy the built wheelhouse into .wheelhouse-stash/ of the workspace, for the
#           Jenkinsfile to stash, so a stage on an agent without the cached path can unstash it.
#   locate  A shard stage or lane: print the wheelhouse's path, the cached one when it is
#           complete there, else the unstashed one under .wheelhouse-stash/. Exit 1 when neither
#           is complete (the Jenkinsfile then unstashes and asks again). Never builds.
#
# $WHEELHOUSE_DIR is the directory wheelhouses live under (a build parameter). Empty: a
# .ralphd-wheelhouse directory beside the agent's job workspaces, shared by every job and
# workspace of the agent, so the shards of one build on one agent all reach one copy.
# The lock hash comes from WHEELHOUSE_LOCK, which Prepare computed once; the architecture
# is this machine's.
set -euo pipefail

ws=${WORKSPACE:-$PWD}
base=${WHEELHOUSE_DIR:-}
[ -n "$base" ] || base="$(dirname "$ws")/.ralphd-wheelhouse"

arch=$(uname -m)
case "$arch" in x86_64|amd64) arch=amd64 ;; aarch64|arm64) arch=arm64 ;; esac

cmd=${1:?"usage: ci/jenkins-wheelhouse.sh lock|build|stage|locate"}
case "$cmd" in
  lock)
    image=${PY_IMAGE:?"PY_IMAGE is the python image the lock hash is computed in"}
    docker run --rm --user "$(id -u):$(id -g)" -v "$ws:/w:ro" -w /w "$image" \
      python ci/wheelhouse.py key --root /w
    ;;
  build)
    image=${PY_IMAGE:?"PY_IMAGE is the python image the wheelhouse is built in"}
    mkdir -p "$base"
    docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp \
      -v "$ws:/w:ro" -v "$base:/out" -w /w "$image" \
      python ci/wheelhouse.py build --root /w --out /out >/dev/null
    docker run --rm --user "$(id -u):$(id -g)" -v "$ws:/w:ro" -w /w "$image" \
      python ci/wheelhouse.py name --root /w | sed "s|^|$base/|"
    ;;
  stage)
    name=$(basename "$("$0" locate)")
    rm -rf "$ws/.wheelhouse-stash"
    mkdir -p "$ws/.wheelhouse-stash"
    cp -a "$base/$name" "$ws/.wheelhouse-stash/$name"
    ;;
  locate)
    lock=${WHEELHOUSE_LOCK:?"WHEELHOUSE_LOCK is the dependency-lock hash Prepare computed"}
    name="$lock-$arch"
    for dir in "$base/$name" "$ws/.wheelhouse-stash/$name"; do
      if [ -f "$dir/.complete" ]; then
        echo "$dir"
        exit 0
      fi
    done
    exit 1
    ;;
  *)
    echo "ci/jenkins-wheelhouse.sh: unknown command $cmd" >&2
    exit 2
    ;;
esac
