# l2/base-worker-venv: the heavy layers of l2/worker-venv (git, the requirements, the account, the user's venv with ralphd's
# dependencies), tagged by a hash of this file, the requirements and the python base only. Never the wheel or any source.
ARG BASE
FROM ${BASE}
RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
COPY requirements-proto.txt requirements-ralphd.txt /tmp/
RUN pip install --no-cache-dir -q -r /tmp/requirements-proto.txt \
 && useradd -u 1000 -m l2 && mkdir /state /opt/mockagent && chown l2 /state /opt/mockagent
USER l2
RUN python -m venv /home/l2/ralphd-venv \
 && /home/l2/ralphd-venv/bin/pip install --no-cache-dir -q -r /tmp/requirements-ralphd.txt
