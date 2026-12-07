#!/bin/sh
# ci/jenkins-wheelhouse.sh lock|arch|build|publish|stage|stash-name|stash-includes|locate -- the CI wheelhouse on an agent (ci/wheelhouse.py,
# docs/ci.md "The wheelhouse").
#
#   lock    Prepare: print the dependency-lock hash of this checkout (WHEELHOUSE_LOCK).
#   build   Prepare: build the wheelhouse for this commit's dependency-lock hash and this
#           machine's architecture under $WHEELHOUSE_DIR, in a throwaway container of $PY_IMAGE
#           (the one step that reaches an index: the site's dependency cache when Prepare chose it,
#           $CI_DEPS_PIP_INDEX_URL, else the public one; docs/ci.md "The dependency cache"). A
#           complete one is reused. Prints its path.
#           The container runs as the lane uid (ci/jenkins-step.sh) and writes only into a
#           scratch directory of the workspace; the agent's own account then publishes the result
#           under $WHEELHOUSE_DIR, so that directory's own modes never change.
#   publish DIR  Copy a finished wheelhouse DIR into $WHEELHOUSE_DIR by an atomic rename, safely
#           against a concurrent build publishing the same name (build uses it; see publish()).
#           Prints its path.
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
#
# POSIX sh (no bash): the agent offers docker, git and a POSIX sh, nothing else (docs/ci.md "The
# agent contract"). Every python call runs through ci/jenkins-step.sh in $PY_IMAGE as the lane uid.
set -eu

ws=${WORKSPACE:-$PWD}
base=${WHEELHOUSE_DIR:-}
[ -n "$base" ] || base="$(dirname "$ws")/.ralphd-wheelhouse"

arch=$(uname -m)
case "$arch" in x86_64|amd64) arch=amd64 ;; aarch64|arm64) arch=arm64 ;; esac

# locate: print the complete wheelhouse's path (the cached one, else the unstashed one), made
# readable by every user first; return 1 when neither is complete.
locate() {
  lock=${WHEELHOUSE_LOCK:?"WHEELHOUSE_LOCK is the dependency-lock hash Prepare computed"}
  name="$lock-$arch"
  for dir in "$base/$name" "$ws/.wheelhouse-stash/$name"; do
    if [ -f "$dir/.complete" ]; then
      chmod -R a+rX "$dir" 2>/dev/null || echo "ci/jenkins-wheelhouse.sh: could not make $dir readable by every user" >&2
      echo "$dir"
      return 0
    fi
  done
  return 1
}

# publish DIR: copy the finished wheelhouse DIR (named <lock>-<arch>) to $base/<name>. Builds may
# run at the same time, on one agent or sharing $WHEELHOUSE_DIR, and may publish the same name at
# once: each copies into a temp directory of its own (node name and pid in it) and renames that onto
# the name. rename(2) of a directory onto a missing name is atomic, so the name only ever holds a
# whole copy; when a neighbour won the race, rename(2) refuses or mv moves the copy inside the
# neighbour's, which is taken straight back out. A complete wheelhouse is never removed or
# replaced (a neighbour may be installing from it). Only the agent contract's tools (no lock
# utility, no sleep), so nothing ever waits on a neighbour.
publish() {
  src=$1
  name=$(basename "$src")
  mkdir -p "$base"
  tmp="$base/.$name.new.$(uname -n).$$"
  rm -rf "$tmp" "$tmp.stale"
  cp -RPp "$src" "$tmp"
  # umask 0 in the build container left group and other write bits: a wheelhouse is read-only
  chmod -R go-w "$tmp"
  if [ ! -f "$base/$name/.complete" ]; then
    if [ -e "$base/$name" ] && [ ! -f "$base/$name/.complete" ]; then
      # an incomplete leftover (no .complete): nobody installs from it; a neighbour may move it first
      mv "$base/$name" "$tmp.stale" 2>/dev/null || true
    fi
    # a neighbour's rename can land between the test and ours: then rename(2) refuses (the name
    # is a non-empty directory) or mv nests the copy inside; either way the neighbour's copy stands
    mv "$tmp" "$base/$name" 2>/dev/null || true
    rm -rf "$base/$name/$(basename "$tmp")"
  fi
  rm -rf "$tmp" "$tmp.stale"
  if [ ! -f "$base/$name/.complete" ]; then
    echo "ci/jenkins-wheelhouse.sh: could not publish $base/$name" >&2
    return 1
  fi
}

cmd=${1:?"usage: ci/jenkins-wheelhouse.sh lock|arch|build|publish|stage|stash-name|stash-includes|locate"}
case "$cmd" in
  lock)
    image=${PY_IMAGE:?"PY_IMAGE is the python image the lock hash is computed in"}
    cd "$ws"
    ci/jenkins-step.sh wheelhouse-lock "$image" -- python ci/wheelhouse.py key --root .
    ;;
  build)
    image=${PY_IMAGE:?"PY_IMAGE is the python image the wheelhouse is built in"}
    cd "$ws"
    name=$(ci/jenkins-step.sh wheelhouse-name "$image" -- python ci/wheelhouse.py name --root .)
    if [ ! -f "$base/$name/.complete" ]; then
      # The lane uid builds into a scratch directory of the workspace (writable for it, like the
      # report's output directories) and the agent's account publishes the finished tree.
      work="$ws/.wheelhouse-build.$$"
      mkdir "$work"
      chmod a+rwx "$work"
      # $CI_DEPS_PIP_INDEX_URL, Prepare's decision (ci/deps_cache.py): the site's cache, or empty for
      # the public index. Passed explicitly; it is no part of the name above.
      # A cache is named by the host's resolver, so its build runs on the host network.
      set -- -v "$work:/out"
      if [ -n "${CI_DEPS_PIP_INDEX_URL:-}" ]; then set -- "$@" --network host; fi
      ci/jenkins-step.sh wheelhouse-build "$image" "$@" -- \
        python ci/wheelhouse.py build --root . --out /out \
        --index-url "${CI_DEPS_PIP_INDEX_URL:-}" >/dev/null
      publish "$work/$name"
    else
      echo "wheelhouse $name: already built" >&2
    fi
    echo "$base/$name"
    ;;
  publish)
    publish "${2:?"usage: ci/jenkins-wheelhouse.sh publish DIR"}"
    echo "$base/$(basename "$2")"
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
    found=$(locate) || exit 1
    name=$(basename "$found")
    mkdir -p "$ws/.wheelhouse-stash"
    if [ "$found" != "$ws/.wheelhouse-stash/$name" ]; then
      rm -rf "$ws/.wheelhouse-stash/$name"
      cp -RPp "$found" "$ws/.wheelhouse-stash/$name"
    fi
    ;;
  locate)
    locate
    ;;
  *)
    echo "ci/jenkins-wheelhouse.sh: unknown command $cmd" >&2
    exit 2
    ;;
esac
