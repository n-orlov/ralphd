# l2/base-worker-uvtool: the heavy layers of l2/worker-uvtool (git, the requirements, uv, the account, ralphd's dependencies
# downloaded for the offline install), tagged by a hash of this file, the requirements and the python base only. Never
# the wheel or any source.
# Every pip install (and download) runs in the pip-packages stage, from the index CI chose: the build ARG PIP_INDEX_URL
# (ci/deps_cache.py; its default is the public index), passed to pip explicitly. The image copies what that stage installed;
# the ARG is declared only there, so the image's config and history never name an index (docs/ci.md "The dependency cache").
ARG BASE
FROM ${BASE} AS pip-packages
ARG PIP_INDEX_URL=https://pypi.org/simple
COPY requirements-proto.txt requirements-ralphd.txt /tmp/
RUN pip install --no-cache-dir -q --prefix /opt/pip-prefix --index-url "${PIP_INDEX_URL}" -r /tmp/requirements-proto.txt uv==0.13.12 \
 && pip download --no-cache-dir -q --index-url "${PIP_INDEX_URL}" -r /tmp/requirements-ralphd.txt -d /tmp/deps

FROM ${BASE}
RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
COPY --from=pip-packages /opt/pip-prefix/ /usr/local/
COPY --from=pip-packages /tmp/deps/ /tmp/deps/
RUN useradd -u 1000 -m l2 && mkdir /state /opt/mockagent && chown l2 /state /opt/mockagent
USER l2
ENV UV_TOOL_DIR=/home/l2/.local/share/uv/tools UV_TOOL_BIN_DIR=/home/l2/.local/bin \
    UV_PYTHON_DOWNLOADS=never UV_NO_CACHE=1 PATH=/home/l2/.local/bin:$PATH
