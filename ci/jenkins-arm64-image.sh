#!/bin/sh
# ci/jenkins-arm64-image.sh -- the full matrix's arm64 build of container/Dockerfile.
#
# Runs on an arm64 agent (the Jenkinsfile's `Arm64 image` stage, only when the
# ARM64_AGENT_LABEL parameter names one). Builds the product image for
# linux/arm64 from the checkout and, as the last step of that same build,
# asserts the image really is arm64 (its dpkg architecture) and that its docker
# CLI and browser run there (the arm64 ones). The build's result is discarded
# (--output type=cacheonly): exporting the image to the agent's daemon is the
# one step that does not fit the stage's bound on a slow arm64 agent (its
# `exporting layers` alone can outlast the bound), and nothing reads the image
# afterwards. A failed assertion fails the build and this script with it.
#
# POSIX sh (no bash): the agent offers docker, git and a POSIX sh, nothing else (docs/ci.md "The
# agent contract"). The Dockerfile reaches `docker build` on its standard input, so there is no
# scratch file to clean up, and the pipeline's status is docker's.
#
# $CI_DEPS_PIP_INDEX_URL and $CI_DEPS_NPM_REGISTRY, Prepare's one decision about the site's dependency
# cache (ci/deps_cache.py; the Jenkinsfile sets both for every later stage, empty meaning the public
# index), reach the build as --build-arg PIP_INDEX_URL / NPM_REGISTRY, each only when set: on the
# fallback the Dockerfile's own ARG defaults, the public indexes, stay in effect. Nothing here asks the
# cache's health again.
set -eu

arch=$(uname -m)
case "$arch" in
  aarch64|arm64) ;;
  *) echo "ci/jenkins-arm64-image.sh: this agent is $arch, not arm64" >&2; exit 2 ;;
esac

set --
if [ -n "${CI_DEPS_PIP_INDEX_URL:-}" ]; then set -- "$@" --build-arg "PIP_INDEX_URL=$CI_DEPS_PIP_INDEX_URL"; fi
if [ -n "${CI_DEPS_NPM_REGISTRY:-}" ]; then set -- "$@" --build-arg "NPM_REGISTRY=$CI_DEPS_NPM_REGISTRY"; fi

check='RUN test "$(dpkg --print-architecture)" = arm64 && docker --version && google-chrome --version'
{ cat container/Dockerfile; printf '\n%s\n' "$check"; } \
  | DOCKER_BUILDKIT=1 docker build --progress=plain --platform linux/arm64 "$@" -f - --output type=cacheonly .
