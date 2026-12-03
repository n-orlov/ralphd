#!/usr/bin/env bash
# ci/jenkins-risky.sh <image> -- the gate's last stage: does this branch's diff against main touch a
# risky path (ci/risky-paths)? Prints `full matrix required` or `full matrix not required`
# (ci/risky_paths.py). Fetches main first when the checkout has no origin/main, and the history
# when the checkout is shallow. The script runs in a throwaway container of <image> as the agent's
# uid: it is stdlib only and the agent needs no python of its own.
set -euo pipefail

image=${1:?"usage: ci/jenkins-risky.sh <image>"}
ws=${WORKSPACE:-$PWD}
cd "$ws"
if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
  git fetch --quiet --unshallow origin
fi
git fetch --quiet origin '+refs/heads/main:refs/remotes/origin/main'
docker run --rm --user "$(id -u):$(id -g)" -v "$ws:/w" -w /w -e HOME=/tmp \
  -e GIT_CONFIG_COUNT=1 -e GIT_CONFIG_KEY_0=safe.directory -e GIT_CONFIG_VALUE_0=/w \
  "$image" python ci/risky_paths.py --base origin/main
