#!/usr/bin/env bash
# ci/jenkins-images.sh -- the Prepare stage's image step: build every image the build needs, once,
# through ImageSet (src/ralphd/testing/l2/images.py), and print one `<role>=<ref>` line per image
# on stdout (the Jenkinsfile reads lane-browser and lane-docker-tier).
#
# What it builds: the L2 stack roles (controller, worker, cli, git), the six install-variant
# workers, and the browser and docker-tier lane images from ci/browser and ci/docker-tier. Each
# tag is a hash of its build context and its base image's digest, so an image the agent's daemon
# already has is never rebuilt. $IMAGE_REGISTRY, when set, is the registry ImageSet pushes to
# (and the other stages pull from, RALPHD_L2_REGISTRY): nothing is pushed otherwise. Build output
# goes to stderr. $L2_IMAGE_ROLES, when set, is a space-separated list of the roles and lane images
# to build instead of all of them (the arm64 worker builds only those its test runs).
#
# It runs in a throwaway container of $PY_IMAGE with a docker CLI, the agent's socket, and a venv
# made offline from the wheelhouse (ci/jenkins-wheelhouse.sh locate): the agent needs no python.
# The CLI is the agent's own when it runs in $PY_IMAGE. An agent whose CLI does not (one linked
# against another C library, such as a musl-based arm64 host) gets the statically linked CLI and
# its plugins copied out of $DOCKER_CLI_IMAGE, a pinned multi-arch image, for its architecture.
set -euo pipefail

DOCKER_CLI_IMAGE=${DOCKER_CLI_IMAGE:-docker:29.5.3-cli@sha256:11e1133c30f3ceb73c6bdc7dfb78b3f9ed8e8e0d1d0400e91c5ec2eb240bf2ff}

ws=${WORKSPACE:-$PWD}
image=${PY_IMAGE:?"PY_IMAGE is the python image this step runs in"}
wh=$(ci/jenkins-wheelhouse.sh locate)
docker_cli=$(command -v docker)
sock=${DOCKER_SOCK:-/var/run/docker.sock}
role_opts=""
for role in ${L2_IMAGE_ROLES:-}; do
  case "$role" in
    *[!a-z0-9-]*) echo "ci/jenkins-images.sh: L2_IMAGE_ROLES holds $role, not a role name" >&2; exit 2 ;;
  esac
  role_opts="$role_opts --role $role"
done
work=$(mktemp -d "$ws/.images-work.XXXXXX")
trap 'rm -rf "$work"' EXIT

mounts=(-v "$sock:/var/run/docker.sock")
if docker run --rm --entrypoint /usr/local/bin/docker -v "$docker_cli:/usr/local/bin/docker:ro" \
     "$image" --version >/dev/null 2>&1; then
  mounts+=(-v "$docker_cli:/usr/local/bin/docker:ro")
  for plugins in /usr/libexec/docker/cli-plugins /usr/lib/docker/cli-plugins /usr/local/lib/docker/cli-plugins; do
    [ -d "$plugins" ] && mounts+=(-v "$plugins:$plugins:ro")
  done
else
  echo "ci/jenkins-images.sh: the agent's docker CLI does not run in $image; using the static one of $DOCKER_CLI_IMAGE" >&2
  mkdir -p "$work/cli"
  cid=$(docker create --label "ralphd.ci=${BUILD_TAG:-local}" "$DOCKER_CLI_IMAGE")
  trap 'docker rm -f "$cid" >/dev/null 2>&1 || true; rm -rf "$work"' EXIT
  docker cp "$cid:/usr/local/bin/docker" "$work/cli/docker" >&2
  docker cp "$cid:/usr/local/libexec/docker/cli-plugins" "$work/cli/cli-plugins" >&2
  docker rm -f "$cid" >/dev/null
  mounts+=(-v "$work/cli/docker:/usr/local/bin/docker:ro"
           -v "$work/cli/cli-plugins:/usr/local/libexec/docker/cli-plugins:ro")
fi
cfg=${DOCKER_CONFIG:-$HOME/.docker}
[ -d "$cfg" ] && mounts+=(-v "$cfg:/tmp/.docker" -e DOCKER_CONFIG=/tmp/.docker)

docker run --rm --user "$(id -u):$(id -g)" --group-add "$(stat -c %g "$sock")" -e HOME=/tmp \
  -e RALPHD_L2_REGISTRY="${IMAGE_REGISTRY:-}" \
  "${mounts[@]}" -v "$wh:$wh:ro" -v "$ws:/w" -w /w "$image" bash -euo pipefail -c '
    python ci/wheelhouse.py install --wheelhouse "'"$wh"'" --venv "/w/'"${work#"$ws"/}"'/venv" >&2
    "/w/'"${work#"$ws"/}"'/venv/bin/python" -m ralphd.testing.l2 images --repo /w \
      --work-dir "/w/'"${work#"$ws"/}"'/ctx"'"$role_opts"'
  '
