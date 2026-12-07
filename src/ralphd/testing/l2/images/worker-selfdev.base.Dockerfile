# l2/base-worker-selfdev: the heavy layers of l2/worker-selfdev (the distribution's python, the worker venv with the proto
# requirements, the account, ralphd's dependencies in the user site), tagged by a hash of this file, the requirements
# and the base only. Never the wheel or any source.
# Every pip install (and download) runs in the pip-packages stage, from the index CI chose: the build ARG PIP_INDEX_URL
# (ci/deps_cache.py; its default is the public index), passed to pip explicitly. The image copies what that stage installed;
# the ARG is declared only there, so the image's config and history never name an index (docs/ci.md "The dependency cache").
# The user-site install runs there too, into a user base the image copies to ~/.local (the image's PYTHONUSERBASE).
ARG BASE
FROM ${BASE} AS system
RUN apt-get update && apt-get install -y --no-install-recommends git python3 python3-pip python3-venv \
 && rm -rf /var/lib/apt/lists/*

FROM system AS pip-packages
ARG PIP_INDEX_URL=https://pypi.org/simple
COPY requirements-proto.txt requirements-ralphd.txt /tmp/
RUN python3 -m venv /opt/l2 \
 && /opt/l2/bin/pip install --no-cache-dir -q --index-url "${PIP_INDEX_URL}" -r /tmp/requirements-proto.txt \
 && mkdir -p /opt/pip-user \
 && PYTHONUSERBASE=/opt/pip-user /usr/bin/python3 -m pip install --user --break-system-packages --no-cache-dir -q \
      --index-url "${PIP_INDEX_URL}" -r /tmp/requirements-ralphd.txt

FROM system
COPY --from=pip-packages /opt/l2/ /opt/l2/
RUN useradd -u 1000 -m l2 && mkdir /state /opt/mockagent && chown l2 /state /opt/mockagent
COPY --from=pip-packages --chown=l2:l2 /opt/pip-user/ /home/l2/.local/
USER l2
ENV HOME=/home/l2 PYTHONUSERBASE=/home/l2/.local
