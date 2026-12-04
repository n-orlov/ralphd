#!/usr/bin/env bash
# ci/jenkins-step.sh <sub-step> <image> [docker run options...] -- <command...>
#
# Run one tool of a controller step (the report's merge, summary, counts and Allure) in a
# throwaway container of <image>, so the agent supplies nothing but docker. A thin sibling of
# ci/jenkins-lane.sh for the steps that are not a test lane (no clone, no limits, no entry script):
#
#   * the command runs as the agent's own uid and gid (--user), so what it writes into the
#     workspace belongs to the agent and the next stage can read, archive or delete it;
#   * the current directory is mounted at its own path and is the working directory, and so is
#     the repository the script sits in when that is another directory;
#   * $WHEELHOUSE, when set, is mounted read-only at its own path and passed in;
#   * HOME is /tmp and no bytecode is written, so the image's user needs nothing of the agent.
#
# Extra options before `--` go to `docker run` as they are (-e, -v). The container's exit status
# is the step's. A step that fails says so on one console line naming <sub-step> and the exit
# code (125 to 127 are docker's own: the daemon, the image or the command could not run).
set -euo pipefail

sub=${1:?"usage: ci/jenkins-step.sh <sub-step> <image> [docker run options...] -- <command...>"}
image=${2:?"usage: ci/jenkins-step.sh <sub-step> <image> [docker run options...] -- <command...>"}
shift 2
opts=()
while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do
  opts+=("$1")
  shift
done
[ "${1:-}" = "--" ] || { echo "ci/jenkins-step.sh: missing -- before the command" >&2; exit 2; }
shift
[ "$#" -gt 0 ] || { echo "ci/jenkins-step.sh: no command" >&2; exit 2; }

here=$(cd "$(dirname "$0")/.." && pwd)
mounts=(-v "$PWD:$PWD")
if [ "$here" != "$PWD" ]; then
  mounts+=(-v "$here:$here:ro")
fi
if [ -n "${WHEELHOUSE:-}" ]; then
  mounts+=(-v "$WHEELHOUSE:$WHEELHOUSE:ro" -e WHEELHOUSE)
fi

status=0
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 \
  "${mounts[@]}" -w "$PWD" ${opts[@]+"${opts[@]}"} "$image" "$@" || status=$?
if [ "$status" -ne 0 ]; then
  echo "ci/jenkins-step.sh: sub-step $sub failed with exit code $status" >&2
fi
exit "$status"
