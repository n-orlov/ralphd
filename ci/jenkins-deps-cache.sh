#!/bin/sh
# ci/jenkins-deps-cache.sh -- Prepare's one decision about the site's dependency cache (ci/deps_cache.py,
# docs/ci.md "The dependency cache"). Reads DEPS_PIP_INDEX_URL, DEPS_NPM_REGISTRY and DEPS_HEALTH_URL
# from the environment (the Jenkinsfile resolves each: the build parameter, else the site's RALPHD_CI_*
# variable) and prints `CI_DEPS_PIP_INDEX_URL=` and `CI_DEPS_NPM_REGISTRY=` on stdout, empty meaning the
# public index. The fallback line, when the health check fails, goes to stderr (the build's console).
# One bounded health request, made from a throwaway container of $PY_IMAGE on the host network (the
# site's cache is named by the host's resolver). POSIX sh: the agent offers docker, git and a POSIX sh.
set -eu

image=${PY_IMAGE:?"PY_IMAGE is the python image the decision runs in"}
ci/jenkins-step.sh deps-cache "$image" --network host \
  -e DEPS_PIP_INDEX_URL="${DEPS_PIP_INDEX_URL:-}" -e DEPS_NPM_REGISTRY="${DEPS_NPM_REGISTRY:-}" \
  -e DEPS_HEALTH_URL="${DEPS_HEALTH_URL:-}" \
  -- python ci/deps_cache.py decide
