# l2/base-worker: the heavy layers of l2/worker (git, the proto requirements, the ralphd venv with its dependencies, the
# account), tagged by a hash of this file, the requirements and the python base only. Never the wheel or any source.
ARG BASE
FROM ${BASE}
RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
COPY requirements-proto.txt requirements-ralphd.txt /tmp/
RUN pip install --no-cache-dir -q -r /tmp/requirements-proto.txt \
 && python -m venv /opt/ralphd && /opt/ralphd/bin/pip install --no-cache-dir -q -r /tmp/requirements-ralphd.txt \
 && useradd -u 1000 -m l2 && mkdir /state && chown l2 /state
