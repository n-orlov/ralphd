# l2/base-worker-uvtool: the heavy layers of l2/worker-uvtool (git, the requirements, uv, the account, ralphd's
# dependencies downloaded for the offline install), tagged by a hash of this file, the requirements and the python base
# only. Never the wheel or any source.
ARG BASE
FROM ${BASE}
RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
COPY requirements-proto.txt requirements-ralphd.txt /tmp/
RUN pip install --no-cache-dir -q -r /tmp/requirements-proto.txt uv==0.13.12 \
 && useradd -u 1000 -m l2 && mkdir /state /opt/mockagent && chown l2 /state /opt/mockagent \
 && pip download --no-cache-dir -q -r /tmp/requirements-ralphd.txt -d /tmp/deps
USER l2
ENV UV_TOOL_DIR=/home/l2/.local/share/uv/tools UV_TOOL_BIN_DIR=/home/l2/.local/bin \
    UV_PYTHON_DOWNLOADS=never UV_NO_CACHE=1 PATH=/home/l2/.local/bin:$PATH
