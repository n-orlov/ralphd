#!/bin/sh
# ci/jenkins-step.sh <sub-step> <image> [docker run options...] -- <command...>
#
# Run one tool of a controller step (the report's merge, summary, counts and Allure) in a
# throwaway container of <image>, so the agent supplies nothing but docker and a POSIX sh. A thin
# sibling of ci/jenkins-lane.sh for the steps that are not a test lane (no clone, no limits, no
# entry script):
#
#   * the command runs as the lane uid and gid, 1000:1000 (--user), as every lane container does,
#     whatever account the agent runs as. Its umask is 0, so what it writes into the workspace
#     the agent can read, archive and delete. It writes only into directories the calling script
#     made writable for it (ci/jenkins-report.sh's output directories);
#   * the current directory is mounted at its own path and is the working directory, and so is
#     the repository the script sits in (read-only) when that is another directory;
#   * $WHEELHOUSE, when set, is mounted read-only at its own path and passed in;
#   * HOME is /tmp and no bytecode is written, so the image's user needs nothing of the agent.
#
# Extra options before `--` go to `docker run` as they are (-e, -v). The container's exit status
# is the step's. A step that fails says so on one console line naming <sub-step> and the exit
# code (125 to 127 are docker's own: the daemon, the image or the command could not run).
#
# POSIX sh on purpose (no bash, no arrays): an agent is assumed to offer docker, git and a POSIX
# sh, nothing else (docs/ci.md "The report step").
set -eu

usage="usage: ci/jenkins-step.sh <sub-step> <image> [docker run options...] -- <command...>"
LANE_USER=1000:1000
sub=${1:?"$usage"}
image=${2:?"$usage"}
shift 2

# Rotate the arguments once: the options before `--` stay first, `--` becomes <image> and the
# image's sh that sets the umask, and the command follows, so the docker run options and the
# command keep their own quoting.
n=$#
seen=0
after=0
while [ "$n" -gt 0 ]; do
  arg=$1
  shift
  n=$((n - 1))
  if [ "$seen" -eq 0 ] && [ "$arg" = "--" ]; then
    seen=1
    set -- "$@" "$image" sh -c 'umask 0 && exec "$@"' jenkins-step
  else
    [ "$seen" -eq 0 ] || after=$((after + 1))
    set -- "$@" "$arg"
  fi
done
[ "$seen" -eq 1 ] || { echo "ci/jenkins-step.sh: missing -- before the command" >&2; exit 2; }
[ "$after" -gt 0 ] || { echo "ci/jenkins-step.sh: no command" >&2; exit 2; }

here=$(cd "$(dirname "$0")/.." && pwd)
set -- -w "$PWD" "$@"
if [ -n "${WHEELHOUSE:-}" ]; then
  set -- -v "$WHEELHOUSE:$WHEELHOUSE:ro" -e WHEELHOUSE "$@"
fi
if [ "$here" != "$PWD" ]; then
  set -- -v "$here:$here:ro" "$@"
fi

status=0
docker run --rm --user "$LANE_USER" -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 \
  -v "$PWD:$PWD" "$@" || status=$?
if [ "$status" -ne 0 ]; then
  echo "ci/jenkins-step.sh: sub-step $sub failed with exit code $status" >&2
fi
exit "$status"
