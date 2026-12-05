# l2/base-controller: the heavy layers of l2/controller (the proto requirements, the account), tagged by a hash of
# this file, the requirements and the python base only. Never the ralphd wheel or any source: the thin top is controller.Dockerfile.
ARG BASE
FROM ${BASE}
COPY requirements-proto.txt /tmp/
RUN pip install --no-cache-dir -q -r /tmp/requirements-proto.txt \
 && useradd -u 1000 -m l2 && mkdir /state && chown l2 /state
