#!/bin/sh
# ci/jenkins-arm64-worker.sh -- the full matrix's arm64 worker check.
#
# Runs on an arm64 agent (the Jenkinsfile's `Arm64 image` stage, only when the ARM64_AGENT_LABEL
# parameter names one), after ci/jenkins-arm64-image.sh built the product image. Its wheelhouse is
# the arm64 one Prepare built for that label: the stage finds it at the cached path or unstashes
# wheelhouse-arm64 (wheelhousePath()) and passes it as $WHEELHOUSE. Nothing here builds a
# wheelhouse or reaches an index: a missing, incomplete or other-architecture one fails the check.
# It builds the L2 images its test runs natively on this agent's daemon (ci/jenkins-images.sh,
# through ImageSet, offline from that wheelhouse), then runs tests/e2e/test_l2_arm64_worker_docker.py in
# the docker-tier lane image: the stack's worker registers with the controller and finishes a
# stub job, with RALPHD_EXPECT_ARCH=arm64 making the test fail when this agent is not arm64.
#
# POSIX sh (no bash): the agent offers docker, git and a POSIX sh, nothing else (docs/ci.md "The
# agent contract"). The image step and the lane run their python in containers.
set -eu

arch=$(uname -m)
case "$arch" in
  aarch64|arm64) ;;
  *) echo "ci/jenkins-arm64-worker.sh: this agent is $arch, not arm64" >&2; exit 2 ;;
esac

: "${PY_IMAGE:?PY_IMAGE is the python image the images are built in}"
: "${WHEELHOUSE_LOCK:?WHEELHOUSE_LOCK is the dependency-lock hash Prepare computed}"
: "${WHEELHOUSE:?WHEELHOUSE is the arm64 wheelhouse the stage located (wheelhousePath())}"
case "$WHEELHOUSE" in
  */"$WHEELHOUSE_LOCK-arm64") ;;
  *) echo "ci/jenkins-arm64-worker.sh: $WHEELHOUSE is not this lock's arm64 wheelhouse" >&2; exit 4 ;;
esac
[ -f "$WHEELHOUSE/.complete" ] || { echo "ci/jenkins-arm64-worker.sh: $WHEELHOUSE is not complete" >&2; exit 4; }
export WHEELHOUSE
export RALPHD_RUN_ID=${RALPHD_RUN_ID:-ci-arm64-worker}-arm64-worker
export RALPHD_EXPECT_ARCH=arm64

# Only the images the worker module runs (the L2 stack's roles and the docker-tier lane): an
# export to a slow arm64 agent's daemon is costly, and the variants and browser lane are unused here.
export L2_IMAGE_ROLES="controller worker cli git lane-docker-tier"
# Native and local: the images go into this agent's daemon and the lane finds them there. The stage
# inherits Prepare's registry, and a registry-backed image step would publish amd64 too.
export IMAGES_LOCAL=1
refs=$(ci/jenkins-images.sh)
image=$(printf '%s\n' "$refs" | sed -n 's/^lane-docker-tier=//p' | head -n 1)
[ -n "$image" ] || { echo "ci/jenkins-arm64-worker.sh: ci/jenkins-images.sh printed no lane-docker-tier image" >&2; exit 3; }

ci/jenkins-lane.sh arm64-worker 40 "$image" \
  --cpus=4 --memory=12g --pids-limit=4096 -v /var/run/docker.sock:/var/run/docker.sock \
  -- ci/jenkins-tier.sh arm64-worker
