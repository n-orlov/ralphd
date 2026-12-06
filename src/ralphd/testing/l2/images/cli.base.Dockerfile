# l2/base-cli: the heavy layers of l2/cli (the venv with ralphd's dependencies and httpx, the account), tagged by a hash
# of this file, the requirements and the python base only. Never the wheel or any source.
ARG BASE
FROM ${BASE}
COPY requirements-ralphd.txt /tmp/
RUN python -m venv /opt/ralphd && /opt/ralphd/bin/pip install --no-cache-dir -q -r /tmp/requirements-ralphd.txt httpx==0.29.0 \
 && useradd -u 1000 -m l2
