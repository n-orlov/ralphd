# l2/base-worker-jobimage: the heavy layers of l2/worker-jobimage (git, the requirements, the job image's account and
# directories), tagged by a hash of this file, the requirements and the python base only. Never the wheel or any source.
ARG BASE
FROM ${BASE}
RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
COPY requirements-proto.txt requirements-ralphd.txt /tmp/
RUN pip install --no-cache-dir -q -r /tmp/requirements-proto.txt -r /tmp/requirements-ralphd.txt \
 && useradd -m -u 1000 -s /bin/bash agent \
 && mkdir -p /state /workspace /run/ralphd /config /opt/mockagent \
 && chown -R agent:agent /state /workspace /run/ralphd /home/agent /opt/mockagent
