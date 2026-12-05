#!/bin/sh
# ci/jenkins-registry-login.sh -- log the image node in to the registry the images are pushed to
# (IMAGE_REGISTRY), or out again. Only Prepare's image step pushes; every other node pulls
# anonymously, so the push credential is bound on that one node and for that one step.
#
#   ci/jenkins-registry-login.sh login    REGISTRY_AUTH_USER / REGISTRY_AUTH_PASS from the Jenkins credential
#   ci/jenkins-registry-login.sh logout
#
# The login goes into $DOCKER_CONFIG (the Docker Hub login's throwaway directory when there is one, else
# a new one beside the workspace that the Jenkinsfile removes), the token to docker on stdin, never on a
# command line. The server is the host part of $IMAGE_REGISTRY.
#
# POSIX sh (no bash): the agent offers docker, git and a POSIX sh, nothing else (docs/ci.md).
set -eu

cfg=${DOCKER_CONFIG:?"DOCKER_CONFIG (the throwaway config directory) is not set"}
server=${IMAGE_REGISTRY:?"IMAGE_REGISTRY is not set"}
server=${server%%/*}

case "${1:-}" in
  login)
    user=${REGISTRY_AUTH_USER:?"REGISTRY_AUTH_USER is not set"}
    mkdir -p "$cfg"
    if [ ! -d "$cfg/cli-plugins" ] && [ -d "$HOME/.docker/cli-plugins" ]; then
      cp -R "$HOME/.docker/cli-plugins" "$cfg/cli-plugins"
    fi
    printf %s "$REGISTRY_AUTH_PASS" | docker login "$server" -u "$user" --password-stdin >/dev/null
    # the image step's container (the lane uid) reads it through a bind mount
    chmod 777 "$cfg"
    chmod 644 "$cfg/config.json"
    echo "registry: logged in to $server as $user on ${NODE_NAME:-this node}"
    ;;
  logout)
    docker logout "$server" >/dev/null 2>&1 || true
    ;;
  *)
    echo "usage: ci/jenkins-registry-login.sh login|logout" >&2
    exit 2
    ;;
esac
