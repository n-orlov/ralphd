# l2/base-worker-pipx: the heavy layers of l2/worker-pipx (git, the requirements, pipx, the account, ralphd's dependencies
# downloaded for the offline install), tagged by a hash of this file, the requirements and the python base only. Never
# the wheel or any source.
ARG BASE
FROM ${BASE}
RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
COPY requirements-proto.txt requirements-ralphd.txt /tmp/
RUN pip install --no-cache-dir -q -r /tmp/requirements-proto.txt pipx==1.8.0 \
 && useradd -u 1000 -m l2 && mkdir /state /opt/mockagent && chown l2 /state /opt/mockagent \
 && pip download --no-cache-dir -q -r /tmp/requirements-ralphd.txt -d /tmp/deps
USER l2
ENV PIPX_HOME=/home/l2/.local/pipx PIPX_BIN_DIR=/home/l2/.local/bin \
    PATH=/home/l2/.local/bin:$PATH
