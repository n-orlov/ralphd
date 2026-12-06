#!/bin/sh
# ci/jenkins-risky.sh <image> -- the gate's last stage: does this branch's diff against main touch a
# risky path (ci/risky-paths)? Prints `full matrix required` or `full matrix not required`
# (ci/risky_paths.py). Fetches main first when the checkout has no origin/main, and the history
# when the checkout is shallow (git, on the agent). The path check is stdlib python and runs
# through ci/jenkins-step.sh in a throwaway container of <image> as the lane uid: the agent needs
# no python of its own, only docker, git and a POSIX sh (docs/ci.md "The agent contract").
set -eu

image=${1:?"usage: ci/jenkins-risky.sh <image>"}
ws=${WORKSPACE:-$PWD}
cd "$ws"
if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
  git fetch --quiet --unshallow origin
fi
git fetch --quiet origin '+refs/heads/main:refs/remotes/origin/main'
ci/jenkins-step.sh risky "$image" \
  -e GIT_CONFIG_COUNT=1 -e GIT_CONFIG_KEY_0=safe.directory -e GIT_CONFIG_VALUE_0="$ws" -- \
  python ci/risky_paths.py --base origin/main
