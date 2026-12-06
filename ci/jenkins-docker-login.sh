#!/bin/sh
# ci/jenkins-docker-login.sh -- log in to Docker Hub into a throwaway DOCKER_CONFIG directory.
# Docker Hub limits anonymous pulls per source address and a fleet shares a few, so every node of the
# build logs in with the pull-only credential the Jenkinsfile's withDockerAuth hands over as
# DOCKER_AUTH_USER / DOCKER_AUTH_PASS. The directory (DOCKER_AUTH_CFG) is beside the node's workspace,
# never the agent's own ~/.docker; the agent's cli-plugins (buildx) are copied in so `docker build`
# still resolves its plugin. The token goes to docker on stdin, never on a command line.
#
# POSIX sh (no bash): the agent offers docker, git and a POSIX sh, nothing else (docs/ci.md).
set -eu

cfg=${DOCKER_AUTH_CFG:?"DOCKER_AUTH_CFG (the throwaway config directory) is not set"}
user=${DOCKER_AUTH_USER:?"DOCKER_AUTH_USER is not set"}

rm -rf "$cfg"
mkdir -p "$cfg"
if [ -d "$HOME/.docker/cli-plugins" ]; then
  cp -R "$HOME/.docker/cli-plugins" "$cfg/cli-plugins"
fi
printf %s "$DOCKER_AUTH_PASS" | DOCKER_CONFIG="$cfg" docker login -u "$user" --password-stdin >/dev/null
# the lane container's uid 1000 reads it through a bind mount
chmod 777 "$cfg"
chmod 644 "$cfg/config.json"
echo "docker hub: logged in as $user on ${NODE_NAME:-this node}"
