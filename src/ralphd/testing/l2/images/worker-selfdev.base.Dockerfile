# l2/base-worker-selfdev: the heavy layers of l2/worker-selfdev (the distribution's python, the worker venv with the proto
# requirements, the account, ralphd's dependencies in the user site), tagged by a hash of this file, the requirements
# and the base only. Never the wheel or any source.
ARG BASE
FROM ${BASE}
RUN apt-get update && apt-get install -y --no-install-recommends git python3 python3-pip python3-venv \
 && rm -rf /var/lib/apt/lists/*
COPY requirements-proto.txt requirements-ralphd.txt /tmp/
RUN python3 -m venv /opt/l2 && /opt/l2/bin/pip install --no-cache-dir -q -r /tmp/requirements-proto.txt \
 && useradd -u 1000 -m l2 && mkdir /state /opt/mockagent && chown l2 /state /opt/mockagent
USER l2
ENV HOME=/home/l2 PYTHONUSERBASE=/home/l2/.local
RUN /usr/bin/python3 -m pip install --user --break-system-packages --no-cache-dir -q -r /tmp/requirements-ralphd.txt
