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
# goes to stderr.
#
# It runs in a throwaway container of $PY_IMAGE with the agent's docker CLI and socket, and a venv
# made offline from the wheelhouse (ci/jenkins-wheelhouse.sh locate): the agent needs no python.
set -euo pipefail

ws=${WORKSPACE:-$PWD}
image=${PY_IMAGE:?"PY_IMAGE is the python image this step runs in"}
wh=$(ci/jenkins-wheelhouse.sh locate)
docker_cli=$(command -v docker)
sock=${DOCKER_SOCK:-/var/run/docker.sock}
work=$(mktemp -d "$ws/.images-work.XXXXXX")
trap 'rm -rf "$work"' EXIT

mounts=(-v "$docker_cli:/usr/local/bin/docker:ro" -v "$sock:/var/run/docker.sock")
for plugins in /usr/libexec/docker/cli-plugins /usr/lib/docker/cli-plugins /usr/local/lib/docker/cli-plugins; do
  [ -d "$plugins" ] && mounts+=(-v "$plugins:$plugins:ro")
done
cfg=${DOCKER_CONFIG:-$HOME/.docker}
[ -d "$cfg" ] && mounts+=(-v "$cfg:/tmp/.docker" -e DOCKER_CONFIG=/tmp/.docker)

docker run --rm --user "$(id -u):$(id -g)" --group-add "$(stat -c %g "$sock")" -e HOME=/tmp \
  -e RALPHD_L2_REGISTRY="${IMAGE_REGISTRY:-}" \
  "${mounts[@]}" -v "$wh:$wh:ro" -v "$ws:/w" -w /w "$image" bash -euo pipefail -c '
    python ci/wheelhouse.py install --wheelhouse "'"$wh"'" --venv "/w/'"${work#"$ws"/}"'/venv" >&2
    "/w/'"${work#"$ws"/}"'/venv/bin/python" -m ralphd.testing.l2 images --repo /w \
      --work-dir "/w/'"${work#"$ws"/}"'/ctx"
  '
