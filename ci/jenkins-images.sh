#!/bin/sh
# ci/jenkins-images.sh -- the Prepare stage's image step: build every image the build needs, once,
# through ImageSet (src/ralphd/testing/l2/images.py), and print one `<role>=<ref>` line per image
# on stdout (the Jenkinsfile reads lane-browser and lane-docker-tier).
#
# What it builds: the L2 stack roles (controller, worker, cli, git), the six install-variant
# workers, the browser and docker-tier lane images from ci/browser and ci/docker-tier, and the job
# base (container/Dockerfile's heavy head and the pinned dependencies, printed as job-base: the
# docker tier's modules build only the recipe's thin tail on it, RALPHD_TEST_JOB_BASE). Each
# tag is a hash of its build context and its base image's digest, so an image the agent's daemon
# already has is never rebuilt. $IMAGE_REGISTRY, when set, is the registry ImageSet pushes to
# (and the other stages pull from, RALPHD_L2_REGISTRY): nothing is pushed otherwise. Build output
# goes to stderr. With a registry, every image is published for linux/amd64 and linux/arm64
# ($IMAGE_PLATFORMS, comma-separated, overrides the pair; RALPHD_L2_PLATFORMS carries it into
# ImageSet), so a cold agent of either architecture pulls each tag and no shard builds one: the
# image agent's buildx must build both (a multi-platform builder). $L2_IMAGE_ROLES, when set, is a space-separated list of the roles and lane images
# to build instead of all of them (the arm64 worker builds only those its test runs).
#
# $CI_DEPS_PIP_INDEX_URL and $CI_DEPS_NPM_REGISTRY, the build's decision about the site's dependency cache
# (ci/deps_cache.py; empty: the public index), are passed to ImageSet, which gives them to each build as
# --build-arg PIP_INDEX_URL / NPM_REGISTRY where the Dockerfile declares them. They are no part of a tag's hash.
#
# It runs through ci/jenkins-step.sh in a throwaway container of $PY_IMAGE as the lane uid, with a
# docker CLI, the agent's socket, and a venv made offline from the wheelhouse (ci/jenkins-wheelhouse.sh
# locate, mounted read-only): the agent needs no python. The container works on a clean checkout of
# the commit under test (a clone under the scratch directory), never on the agent's own workspace,
# which the lane uid cannot write. POSIX sh (no bash): the agent offers docker, git and a POSIX sh,
# nothing else (docs/ci.md "The agent contract").
# Before the build it requires $PY_IMAGE to be a multi-architecture index (ci/py_image_index.py): the
# unit and component stages run in it on agents of either architecture.
# The CLI is the agent's own when it runs in $PY_IMAGE. An agent whose CLI does not (one linked
# against another C library, such as a musl-based arm64 host) gets the statically linked CLI and
# its plugins copied out of $DOCKER_CLI_IMAGE, a pinned multi-arch image, for its architecture.
set -eu

# $IMAGES_LOCAL: the images are built into this agent's daemon and used from it, never published or
# pulled (the arm64 worker: a registry-backed ImageSet would publish the other architecture too,
# which a node never builds). A registry the stage inherited from Prepare is left out.
if [ -n "${IMAGES_LOCAL:-}" ]; then
  IMAGE_REGISTRY=""
  IMAGE_PLATFORMS=""
  export IMAGE_REGISTRY IMAGE_PLATFORMS
fi

DOCKER_CLI_IMAGE=${DOCKER_CLI_IMAGE:-docker:29.5.3-cli@sha256:11e1133c30f3ceb73c6bdc7dfb78b3f9ed8e8e0d1d0400e91c5ec2eb240bf2ff}

ws=${WORKSPACE:-$PWD}
image=${PY_IMAGE:?"PY_IMAGE is the python image this step runs in"}
cd "$ws"
wh=$(ci/jenkins-wheelhouse.sh locate)
docker_cli=$(command -v docker)
sock=${DOCKER_SOCK:-/var/run/docker.sock}
roles=""
for role in ${L2_IMAGE_ROLES:-}; do
  case "$role" in
    *[!a-z0-9-]*) echo "ci/jenkins-images.sh: L2_IMAGE_ROLES holds $role, not a role name" >&2; exit 2 ;;
  esac
  roles="$roles $role"
done
work="$ws/.images-work.$$"
mkdir "$work"
trap 'rm -rf "$work" 2>/dev/null || true' EXIT
# A clean checkout of the commit under test for ImageSet to build the wheel from (the build writes
# next to its source, and the lane uid cannot write the agent's workspace).
commit=${GIT_COMMIT:-$(git rev-parse HEAD)}
git clone --quiet --local --no-hardlinks --no-checkout "$ws" "$work/src"
git -C "$work/src" checkout --quiet --detach "$commit"

# The docker options of the container, in one positional list: the socket and its group, the
# registry, the wheelhouse (ci/jenkins-step.sh mounts it read-only), the docker CLI and its config.
set -- -v "$sock:/var/run/docker.sock" --group-add "$(ls -lnL "$sock" | awk '{print $4}')" \
  -e RALPHD_L2_REGISTRY="${IMAGE_REGISTRY:-}" -e PY_IMAGE="$image" -e RALPHD_L2_FORCE="${IMAGES_FORCE:-}" \
  -e CI_DEPS_PIP_INDEX_URL="${CI_DEPS_PIP_INDEX_URL:-}" -e CI_DEPS_NPM_REGISTRY="${CI_DEPS_NPM_REGISTRY:-}"
if [ -n "${IMAGE_REGISTRY:-}" ]; then
  # --network host: the registry is named by the host's resolver (a tailnet name does not resolve
  # through the container's default one), and without it ImageSet would find every tag absent
  set -- "$@" --network host -e RALPHD_L2_PLATFORMS="${IMAGE_PLATFORMS-linux/amd64,linux/arm64}"
fi
if ci/jenkins-step.sh docker-cli-probe "$image" -v "$docker_cli:/usr/local/bin/docker:ro" \
     -- /usr/local/bin/docker --version >/dev/null 2>&1; then
  set -- "$@" -v "$docker_cli:/usr/local/bin/docker:ro"
  for plugins in /usr/libexec/docker/cli-plugins /usr/lib/docker/cli-plugins /usr/local/lib/docker/cli-plugins; do
    if [ -d "$plugins" ]; then set -- "$@" -v "$plugins:$plugins:ro"; fi
  done
else
  echo "ci/jenkins-images.sh: the agent's docker CLI does not run in $image; using the static one of $DOCKER_CLI_IMAGE" >&2
  mkdir -p "$work/cli"
  cid=$(docker create --label "ralphd.ci=${BUILD_TAG:-local}" "$DOCKER_CLI_IMAGE")
  trap 'docker rm -f "$cid" >/dev/null 2>&1 || true; rm -rf "$work" 2>/dev/null || true' EXIT
  docker cp "$cid:/usr/local/bin/docker" "$work/cli/docker" >&2
  docker cp "$cid:/usr/local/libexec/docker/cli-plugins" "$work/cli/cli-plugins" >&2
  docker rm -f "$cid" >/dev/null
  set -- "$@" -v "$work/cli/docker:/usr/local/bin/docker:ro" \
    -v "$work/cli/cli-plugins:/usr/local/libexec/docker/cli-plugins:ro"
fi
# The agent's docker config (registry credentials), only when the lane uid can read it. A pool agent
# runs as another user and keeps its config owner-only: mounted as it is, the CLI warns that it
# cannot open config.json and then finds none of its plugins, so `docker build` is an unknown command.
# The CLI also writes into the directory (buildx/instances, activity), so the whole tree has to be
# readable and writable for the lane uid, or `docker build` stops on "stat .../buildx/instances:
# permission denied". The probe mounts it writable (a read-only mount reads as not writable to find).
cfg=${DOCKER_CONFIG:-$HOME/.docker}
if [ -d "$cfg" ]; then
  if ci/jenkins-step.sh docker-config-probe "$image" -v "$cfg:/tmp/.docker" \
       -- sh -c 'ls /tmp/.docker >/dev/null && { [ ! -e /tmp/.docker/config.json ] || cat /tmp/.docker/config.json >/dev/null; } && [ -z "$(find /tmp/.docker \( -type d \( ! -readable -o ! -writable -o ! -executable \) -o -type f ! -readable \) -print 2>&1)" ]' \
       >/dev/null 2>&1; then
    set -- "$@" -v "$cfg:/tmp/.docker" -e DOCKER_CONFIG=/tmp/.docker
  else
    echo "ci/jenkins-images.sh: $cfg is not readable by the lane uid (or not writable for it); the images build without the agent's docker config (no registry credentials)" >&2
  fi
fi
# the container writes the venv and the build contexts here, and the wheel's build next to its source
chmod -R a+rwX "$work"

# The command: install the venv offline from the wheelhouse, then run ImageSet from it. $1 is the
# scratch directory, the roles follow as `--role <name>` pairs.
set -- "$@" -- sh -c '
  set -eu
  work=$1
  shift
  python ci/wheelhouse.py install --wheelhouse "$WHEELHOUSE" --venv "$work/venv" >&2
  python ci/py_image_index.py "$PY_IMAGE" >&2
  "$work/venv/bin/python" -m ralphd.testing.l2 images --repo "$work/src" --work-dir "$work/ctx" "$@"
' images "$work"
for role in $roles; do
  set -- "$@" --role "$role"
done
# $IMAGES_MODE selects one step of a build split by architecture (the default builds everything here):
# plan prints each tag and pinned base as JSON, check prints the heavy roles the registry lacks, half builds $IMAGES_PLATFORM natively on this node
# and pushes its half, merge makes each tag serve $IMAGE_PLATFORMS out of the halves.
# $IMAGES_PINNED, the JSON plan printed, makes the half and merge steps plan the same tags.
case "${IMAGES_MODE:-}" in
  "") ;;
  plan) set -- "$@" --plan ;;
  check) set -- "$@" --check ;;
  half) set -- "$@" --half "${IMAGES_PLATFORM:?"IMAGES_PLATFORM is the platform a half builds"}" ;;
  merge) set -- "$@" --merge ;;
  *) echo "ci/jenkins-images.sh: IMAGES_MODE is plan, check, half or merge, not $IMAGES_MODE" >&2; exit 2 ;;
esac
# $IMAGES_HEAVY: only the heavy images the images job publishes (the bases, git, the lane images): no
# wheel is built and none of the source is read. $IMAGES_FORCE: rebuild what the registry already serves.
if [ -n "${IMAGES_HEAVY:-}" ]; then set -- "$@" --heavy; fi
if [ -n "${IMAGES_PINNED:-}" ]; then
  printf '%s' "$IMAGES_PINNED" > "$work/pinned.json"
  chmod a+r "$work/pinned.json"
  set -- "$@" --pinned "$work/pinned.json"
fi
WHEELHOUSE="$wh"
export WHEELHOUSE
ci/jenkins-step.sh images "$image" "$@"
