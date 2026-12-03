#!/usr/bin/env bash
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
#     lands in .lanes/<lane>/evidence (ci/jenkins-report.sh lists it).
#   * The container is labelled ralphd.ci=$BUILD_TAG; the Jenkinsfile removes
#     whatever is left with that label when the build ends, aborts included.
#
# Nothing here builds an image or reaches an index. The image is the tag Prepare built through
# ImageSet (ci/jenkins-images.sh); a tag this daemon lacks is pulled from $IMAGE_REGISTRY when one
# is set, and fails the lane otherwise. The lane's venv is made offline from $WHEELHOUSE
# (ci/jenkins-venv.sh), which is mounted read-only at its own path. RALPHD_L2_NO_BUILD makes the
# tests' own ImageSet refuse a build too (RALPHD_L2_REGISTRY: the registry to pull from).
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
set -euo pipefail

lane=${1:?usage}; minutes=${2:?usage}; image=${3:?usage}; shift 3
opts=()
shard_sizing=0
while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do
  if [ "$1" = "--shard-sizing" ]; then shard_sizing=1; else opts+=("$1"); fi
  shift
done
[ "${1:-}" = "--" ] || { echo "ci/jenkins-lane.sh: missing -- before the command" >&2; exit 2; }
shift
[ "$#" -gt 0 ] || { echo "ci/jenkins-lane.sh: no command" >&2; exit 2; }

if [ "$shard_sizing" = 1 ]; then
  shard_cpus=${SHARD_CPUS:-4}
  shard_memory=${SHARD_MEMORY:-12g}
  shard_workers=${SHARD_WORKERS:-4}
  [[ "$shard_cpus" =~ ^[1-9][0-9]*$ ]] || { echo "ci/jenkins-lane.sh: SHARD_CPUS must be a positive integer, got '$shard_cpus'" >&2; exit 2; }
  [[ "$shard_memory" =~ ^[1-9][0-9]*[bkmg]$ ]] || { echo "ci/jenkins-lane.sh: SHARD_MEMORY must be digits and one of b, k, m, g, got '$shard_memory'" >&2; exit 2; }
  [[ "$shard_workers" =~ ^[1-9][0-9]*$ ]] || { echo "ci/jenkins-lane.sh: SHARD_WORKERS must be a positive integer, got '$shard_workers'" >&2; exit 2; }
  opts=("--cpus=$shard_cpus" "--memory=$shard_memory" "${opts[@]}")
  export SHARD_WORKERS="$shard_workers"
fi
if [ "${RALPHD_LANE_DRY_RUN:-}" = 1 ]; then
  echo "docker-options: ${opts[*]:-}"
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
# The product-unchanged guard (tests/component/docs/test_product_unchanged.py) compares the commit
# with origin/main and fails without it. A branch build's checkout fetches only its own branch, and
# a local clone carries none of the workspace's remote-tracking refs, so main is fetched afresh into
# the workspace (a ref update: the objects are mostly there) and handed to the lane's clone.
if ! git -C "$ws" fetch --quiet --no-tags origin +refs/heads/main:refs/remotes/origin/main; then
  echo "ci/jenkins-lane.sh: could not fetch main from origin; the product-unchanged guard fails without it" >&2
fi
if git -C "$ws" rev-parse --verify -q refs/remotes/origin/main >/dev/null; then
  git -C "$root/src" fetch --quiet --no-tags "$ws" +refs/remotes/origin/main:refs/remotes/origin/main
fi

if [[ "$image" == ralphd-l2-* || "$image" == */l2/* ]] && ! docker image inspect "$image" >/dev/null 2>&1; then
  if [ -n "${IMAGE_REGISTRY:-}" ]; then
    docker pull -q "$image" >/dev/null
  else
    echo "ci/jenkins-lane.sh: image $image is not on this agent and no IMAGE_REGISTRY is set: Prepare builds it once on its own agent, a lane never does" >&2
    exit 3
  fi
fi
wheelhouse_opts=()
if [ -n "${WHEELHOUSE:-}" ]; then
  wheelhouse_opts=(-v "$WHEELHOUSE:$WHEELHOUSE:ro" -e WHEELHOUSE)
fi

tag=$(printf '%s' "${BUILD_TAG:-local}" | tr -c 'A-Za-z0-9_.-' '-')
name="ralphd-ci-$tag-$lane"
docker_gid=""
if [ -S /var/run/docker.sock ]; then
  docker_gid=$(stat -c %g /var/run/docker.sock)
fi

cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; }
trap 'cleanup; exit 143' TERM INT

echo "lane $lane: $image, ${opts[*]:-no limits}, bound ${minutes} min, commit $commit"
docker run --rm --init --name "$name" --label "ralphd.ci=${BUILD_TAG:-local}" \
  --user 0:0 \
  -v "$root:$root" -w "$root/src" \
  -e CI_UID=1000 -e CI_GID=1000 -e CI_DOCKER_GID="$docker_gid" -e CI_LANE_ROOT="$root" \
  -e RALPHD_JOB_STARTED_AT="$(date +%s)" -e RALPHD_JOB_BOUND_MINUTES="$minutes" \
  -e RALPHD_TIMEOUT_EVIDENCE_DIR="$root/evidence" \
  -e ALLURE_RUNNER_IMAGE="$image" \
  -e GIT_COMMIT="$commit" -e BRANCH_NAME -e JOB_NAME -e BUILD_NUMBER -e BUILD_URL \
  -e RALPHD_RUN_ID -e RALPHD_EXPECT_ARCH -e RALPHD_TEST_WAIT_SCALE -e SHARD_TARGET_SECONDS -e SHARD_COUNT -e SHARD_WORKERS \
  -e RALPHD_L2_NO_BUILD=1 -e RALPHD_L2_REGISTRY="${IMAGE_REGISTRY:-}" \
  "${wheelhouse_opts[@]}" "${opts[@]}" \
  "$image" bash "$root/src/ci/jenkins-lane-entry.sh" "$@" &
wait $!
