#!/usr/bin/env bash
# ci/jenkins-venv.sh [--only NAME ...] [--no-project] -- the venv of a shard stage or a lane, at
# .venv of the checkout, created offline from the wheelhouse $WHEELHOUSE names (ci/wheelhouse.py
# install: `pip install --no-index --find-links`). It runs inside the lane's container, which
# ci/jenkins-lane.sh gave the wheelhouse read-only at its own path. With no WHEELHOUSE it fails
# rather than reaching an index: a stage that installs from the network is a defect.
set -euo pipefail

: "${WHEELHOUSE:?the lane has no wheelhouse (ci/jenkins-lane.sh passes it from the stage)}"
exec python3 ci/wheelhouse.py install --wheelhouse "$WHEELHOUSE" --venv .venv "$@"
