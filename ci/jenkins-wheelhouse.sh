#!/usr/bin/env bash
# ci/jenkins-wheelhouse.sh lock|arch|build|stage|stash-name|stash-includes|locate -- the CI wheelhouse on an agent (ci/wheelhouse.py,
# docs/ci.md "The wheelhouse").
#
#   lock    Prepare: print the dependency-lock hash of this checkout (WHEELHOUSE_LOCK).
#   build   Prepare: build the wheelhouse for this commit's dependency-lock hash and this
#           machine's architecture under $WHEELHOUSE_DIR, in a throwaway container of $PY_IMAGE
#           (the one step that reaches an index). A complete one is reused. Prints its path.
#   arch    Print this machine's architecture as the wheelhouse names it (amd64 or arm64).
#   stage   Prepare: copy this machine's built wheelhouse into .wheelhouse-stash/ of the workspace,
#           for the Jenkinsfile to stash, so a stage on an agent without the cached path can
#           unstash it. Only this architecture's directory is written or replaced.
#   stash-name      The Jenkins stash holding this machine's architecture's wheelhouse
#                   (wheelhouse-<arch>): one stash per architecture, so an agent of one
#                   architecture never receives, or is satisfied by, another's wheels.
#   stash-includes  The stash's includes pattern: only this architecture's directory.
#   locate  A shard stage or lane: print the wheelhouse's path, the cached one when it is
#           complete there, else the unstashed one under .wheelhouse-stash/. Exit 1 when neither
#           is complete (the Jenkinsfile then unstashes and asks again). Never builds. The one it
#           prints is made readable by every user first: the lane installs from it as uid 1000
#           (ci/jenkins-lane-entry.sh), which need not be the agent's user that built or unstashed it.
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

cmd=${1:?"usage: ci/jenkins-wheelhouse.sh lock|arch|build|stage|stash-name|stash-includes|locate"}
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
  arch)
    echo "$arch"
    ;;
  stash-name)
    echo "wheelhouse-$arch"
    ;;
  stash-includes)
    echo ".wheelhouse-stash/${WHEELHOUSE_LOCK:?"WHEELHOUSE_LOCK is the dependency-lock hash Prepare computed"}-$arch/**"
    ;;
  stage)
    found=$("$0" locate)
    name=$(basename "$found")
    mkdir -p "$ws/.wheelhouse-stash"
    if [ "$found" != "$ws/.wheelhouse-stash/$name" ]; then
      rm -rf "$ws/.wheelhouse-stash/$name"
      cp -a "$found" "$ws/.wheelhouse-stash/$name"
    fi
    ;;
  locate)
    lock=${WHEELHOUSE_LOCK:?"WHEELHOUSE_LOCK is the dependency-lock hash Prepare computed"}
    name="$lock-$arch"
    for dir in "$base/$name" "$ws/.wheelhouse-stash/$name"; do
      if [ -f "$dir/.complete" ]; then
        chmod -R a+rX "$dir" 2>/dev/null || echo "ci/jenkins-wheelhouse.sh: could not make $dir readable by every user" >&2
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
