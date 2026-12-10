#!/bin/sh
# ci/jenkins-lane.sh <lane> <minutes> <image> [docker run options...] -- <command...>
#
# Run one CI lane of the Jenkinsfile in its own container on the agent.
#
#   * The lane gets its own checkout of the commit under test at
#     .lanes/<lane>/src (a local clone of the workspace), so lanes running in
#     parallel never share a .venv, an egg-info or a test's litter.
#   * .lanes/<lane> is mounted at its own host path and the command runs in
#     src/, so a sibling container the lane starts resolves every bind mount
#     under it (the docker tier needs that).
#   * The command runs as uid/gid 1000, as the tiers always have
#     (ci/jenkins-lane-entry.sh hands .lanes/<lane> to it and creates a `ci`
#     account when the image has none): several tests expect a uid-1000
#     account, the agent identity a ralphd job image carries. The agent's own
#     uid gets the files back from ci/jenkins-reap.sh.
#   * <minutes> is the lane's Jenkins stage timeout. It is stamped as
#     RALPHD_JOB_STARTED_AT / RALPHD_JOB_BOUND_MINUTES, so scripts/run_bounded.sh
#     clamps every inner bound to what is left of it, and its expiry evidence
#     lands in .lanes/<lane>/evidence (ci/jenkins-report.sh lists it). The start is
#     stamped by the entry script inside the container, not on the agent.
#   * The container is labelled ralphd.ci=$BUILD_TAG; the Jenkinsfile removes
#     whatever is left with that label when the build ends, aborts included.
#
# Nothing here builds an image or reaches an index. The image is the tag Prepare built through
# ImageSet (ci/jenkins-images.sh); a tag this daemon lacks is pulled from $IMAGE_REGISTRY when one
# is set, and fails the lane otherwise. The lane's venv is made offline from $WHEELHOUSE
# (ci/jenkins-venv.sh), which is mounted read-only at its own path. RALPHD_L2_NO_BUILD makes the
# tests' own ImageSet refuse a build too (RALPHD_L2_REGISTRY: the registry to pull from).
# RALPHD_TEST_JOB_BASE, when the Jenkinsfile set it, is the prebuilt heavy head of the job image:
# the docker tier's modules pull it and build only container/Dockerfile's thin tail on it, once
# per shard (tests/docker_image_share.py), instead of the whole recipe each. That tail pip-installs
# ralphd, from the pip index Prepare chose: CI_DEPS_PIP_INDEX_URL (ci/deps_cache.py; empty: the public
# index) goes in as RALPHD_TEST_PIP_INDEX_URL, which only the tail's build reads (as its PIP_INDEX_URL
# build argument, left out when empty). The lane makes no health check of its own.
#
# Extra options before `--` go to `docker run` as they are (CPU, memory and
# pid limits, the docker socket). The one exception is the token --shard-sizing: a shard stage
# asks for its sizing by it and this script resolves it from the shard's own inputs, so a small
# node is not given the dedicated agent's numbers:
#   SHARD_CPUS     docker --cpus (a positive integer; default 4)
#   SHARD_MEMORY   docker --memory (digits and one of b, k, m, g; default 12g)
#   SHARD_WORKERS  pytest-xdist -n of the unit, component and browser-free shards (default 4)
# The resolved workers value is passed into the container as SHARD_WORKERS (ci/jenkins-tier.sh).
# RALPHD_LANE_DRY_RUN=1 prints the resolved `docker run` options and the workers value and exits
# before the lane touches git or docker (the lane script's own test drives it).
#
# POSIX sh (no bash, no arrays): the agent offers docker, git and a POSIX sh, nothing else
# (docs/ci.md "The agent contract"). Everything the lane runs is inside the container.

set -eu

# $IMAGES_LOCAL: the images are built into this agent's daemon and used from it, never published or
# pulled (the arm64 worker: a registry-backed ImageSet would publish the other architecture too,
# which a node never builds). A registry the stage inherited from Prepare is left out.
if [ -n "${IMAGES_LOCAL:-}" ]; then
  IMAGE_REGISTRY=""
  IMAGE_PLATFORMS=""
  export IMAGE_REGISTRY IMAGE_PLATFORMS
fi

usage="usage: ci/jenkins-lane.sh <lane> <minutes> <image> [docker run options...] -- <command...>"
lane=${1:?"$usage"}
minutes=${2:?"$usage"}
image=${3:?"$usage"}
shift 3

# Rotate the arguments once: the options before `--` stay first (nopts of them), `--` stays as the
# marker, the command follows, so every option and command word keeps its own quoting.
nopts=0
after=0
seen=0
shard_sizing=0
n=$#
while [ "$n" -gt 0 ]; do
  arg=$1
  shift
  n=$((n - 1))
  if [ "$seen" -eq 0 ] && [ "$arg" = "--" ]; then
    seen=1
    set -- "$@" "$arg"
  elif [ "$seen" -eq 0 ] && [ "$arg" = "--shard-sizing" ]; then
    shard_sizing=1
  else
    if [ "$seen" -eq 0 ]; then nopts=$((nopts + 1)); else after=$((after + 1)); fi
    set -- "$@" "$arg"
  fi
done
[ "$seen" -eq 1 ] || { echo "ci/jenkins-lane.sh: missing -- before the command" >&2; exit 2; }
[ "$after" -gt 0 ] || { echo "ci/jenkins-lane.sh: no command" >&2; exit 2; }

if [ "$shard_sizing" = 1 ]; then
  shard_cpus=${SHARD_CPUS:-4}
  shard_memory=${SHARD_MEMORY:-12g}
  shard_workers=${SHARD_WORKERS:-4}
  case "$shard_cpus" in
    ""|*[!0-9]*|0*) echo "ci/jenkins-lane.sh: SHARD_CPUS must be a positive integer, got '$shard_cpus'" >&2; exit 2 ;;
  esac
  memory_digits=${shard_memory%?}
  memory_unit=${shard_memory#"$memory_digits"}
  case "$memory_digits" in
    ""|*[!0-9]*|0*) memory_unit=bad ;;
  esac
  case "$memory_unit" in
    b|k|m|g) ;;
    *) echo "ci/jenkins-lane.sh: SHARD_MEMORY must be digits and one of b, k, m, g, got '$shard_memory'" >&2; exit 2 ;;
  esac
  case "$shard_workers" in
    ""|*[!0-9]*|0*) echo "ci/jenkins-lane.sh: SHARD_WORKERS must be a positive integer, got '$shard_workers'" >&2; exit 2 ;;
  esac
  set -- "--cpus=$shard_cpus" "--memory=$shard_memory" "$@"
  nopts=$((nopts + 2))
  SHARD_WORKERS="$shard_workers"
  export SHARD_WORKERS
fi
shown=""
i=0
for opt in "$@"; do
  [ "$i" -lt "$nopts" ] || break
  shown="${shown:+$shown }$opt"
  i=$((i + 1))
done
if [ "${RALPHD_LANE_DRY_RUN:-}" = 1 ]; then
  echo "docker-options: $shown"
  echo "workers: ${SHARD_WORKERS:-}"
  exit 0
fi

ws=${WORKSPACE:-$PWD}
commit=${GIT_COMMIT:-$(git -C "$ws" rev-parse HEAD)}
root="$ws/.lanes/$lane"
rm -rf "$root"
mkdir -p "$root/evidence"
# --no-hardlinks: the entry script chowns the lane's tree to uid 1000, and a
# hardlinked pack would carry that to the workspace's own .git, after which
# the next lane's clone may not link it (fs.protected_hardlinks).
git clone --quiet --local --no-hardlinks --no-checkout "$ws" "$root/src"
git -C "$root/src" checkout --quiet --detach "$commit"
# Tests that compare the commit with origin/main need that ref. A branch build's checkout fetches
# only its own branch, and a local clone carries none of the workspace's remote-tracking refs, so
# main is fetched afresh into the workspace (a ref update: the objects are mostly there) and handed
# to the lane's clone.
if ! git -C "$ws" fetch --quiet --no-tags origin +refs/heads/main:refs/remotes/origin/main; then
  echo "ci/jenkins-lane.sh: could not fetch main from origin; tests that compare with it fail without it" >&2
fi
if git -C "$ws" rev-parse --verify -q refs/remotes/origin/main >/dev/null; then
  git -C "$root/src" fetch --quiet --no-tags "$ws" +refs/remotes/origin/main:refs/remotes/origin/main
fi

case "$image" in
  ralphd-l2-*|*/l2/*)
    if ! docker image inspect "$image" >/dev/null 2>&1; then
      if [ -n "${IMAGE_REGISTRY:-}" ]; then
        docker pull -q "$image" >/dev/null
      else
        echo "ci/jenkins-lane.sh: image $image is not on this agent and no IMAGE_REGISTRY is set: Prepare builds it once on its own agent, a lane never does" >&2
        exit 3
      fi
    fi
    ;;
esac
if [ -n "${WHEELHOUSE:-}" ]; then
  set -- -v "$WHEELHOUSE:$WHEELHOUSE:ro" -e WHEELHOUSE "$@"
fi

# The Docker Hub login the Jenkinsfile made for this node (withDockerAuth: a throwaway DOCKER_CONFIG,
# only when it is set), so the docker CLI inside the lane (the L2 tests' pulls and builds) is
# authenticated too. The directory is world-writable and config.json world-readable: the lane runs as uid 1000.
if [ -n "${DOCKER_CONFIG:-}" ] && [ -r "$DOCKER_CONFIG/config.json" ]; then
  set -- -v "$DOCKER_CONFIG:/tmp/.docker-hub" -e DOCKER_CONFIG=/tmp/.docker-hub "$@"
fi

tag=$(printf '%s' "${BUILD_TAG:-local}" | tr -c 'A-Za-z0-9_.-' '-')
name="ralphd-ci-$tag-$lane"
docker_gid=""
if [ -S /var/run/docker.sock ]; then
  # the group of the socket (ls -n prints numeric ids; -L follows a symlink to the socket)
  docker_gid=$(ls -lnL /var/run/docker.sock | awk '{print $4}')
fi

# The marker `--` becomes the image and the entry script inside it (bash there: the lane image's
# own); the options stay before, the lane's command after.
n=$#
seen=0
while [ "$n" -gt 0 ]; do
  arg=$1
  shift
  n=$((n - 1))
  if [ "$seen" -eq 0 ] && [ "$arg" = "--" ]; then
    seen=1
    set -- "$@" "$image" bash "$root/src/ci/jenkins-lane-entry.sh"
  else
    set -- "$@" "$arg"
  fi
done

cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; }
trap 'cleanup; exit 143' TERM INT

echo "lane $lane: $image, ${shown:-no limits}, bound ${minutes} min, commit $commit"
# The lane's output is also kept in $ws/.tries/<lane>.log (and its exit status beside it), outside the mount,
# so the Jenkinsfile's twoTries can read the tail of a failed try (ci/failure_class.py) before the node's
# workspace is removed. The exit status stays docker's own.
tries="$ws/.tries"
mkdir -p "$tries"
rm -f "$tries/$lane.status"
{ st=0; docker run --rm --init --name "$name" --label "ralphd.ci=${BUILD_TAG:-local}" \
  --user 0:0 \
  -v "$root:$root" -w "$root/src" \
  -e CI_UID=1000 -e CI_GID=1000 -e CI_DOCKER_GID="$docker_gid" -e CI_LANE_ROOT="$root" \
  -e RALPHD_JOB_BOUND_MINUTES="$minutes" \
  -e RALPHD_TIMEOUT_EVIDENCE_DIR="$root/evidence" \
  -e ALLURE_RUNNER_IMAGE="$image" \
  -e GIT_COMMIT="$commit" -e BRANCH_NAME -e JOB_NAME -e BUILD_NUMBER -e BUILD_URL \
  -e RALPHD_RUN_ID -e RALPHD_EXPECT_ARCH -e RALPHD_TEST_WAIT_SCALE -e SHARD_TARGET_SECONDS -e SHARD_COUNT -e SHARD_WORKERS \
  -e RALPHD_L2_NO_BUILD=1 -e RALPHD_L2_REGISTRY="${IMAGE_REGISTRY:-}" \
  -e RALPHD_TEST_JOB_BASE -e RALPHD_TEST_PIP_INDEX_URL="${CI_DEPS_PIP_INDEX_URL:-}" \
  "$@" || st=$?; echo "$st" >"$tries/$lane.status"; } 2>&1 | awk -v out="$tries/$lane.log" '{ print; print > out; fflush(); fflush(out) }' &
wait $!
status=143
[ ! -s "$tries/$lane.status" ] || status=$(cat "$tries/$lane.status")
exit "$status"
