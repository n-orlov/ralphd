#!/usr/bin/env bash
# ci/jenkins-arm64-image.sh -- the full matrix's arm64 build of container/Dockerfile.
#
# Runs on an arm64 agent (the Jenkinsfile's `Arm64 image` stage, only when the
# ARM64_AGENT_LABEL parameter names one). Builds the product image for
# linux/arm64 from the checkout, asserts the image really is arm64 and that its
# docker CLI and browser are the arm64 ones, and removes the image again.
set -euo pipefail

arch=$(uname -m)
case "$arch" in
  aarch64|arm64) ;;
  *) echo "ci/jenkins-arm64-image.sh: this agent is $arch, not arm64" >&2; exit 2 ;;
esac

tag="ralphd:arm64-ci-$(printf %s "${BUILD_TAG:-local}" | tr -c 'a-zA-Z0-9_.-' '-' | tr 'A-Z' 'a-z')"
trap 'docker image rm -f "$tag" >/dev/null 2>&1 || true' EXIT

DOCKER_BUILDKIT=1 docker build --platform linux/arm64 -f container/Dockerfile -t "$tag" .
test "$(docker image inspect --format '{{.Architecture}}' "$tag")" = arm64
docker run --rm --entrypoint docker "$tag" --version
docker run --rm --entrypoint google-chrome "$tag" --version
