# l2/base-controller: the heavy layers of l2/controller (the proto requirements, the account), tagged by a hash of
# this file, the requirements and the python base only. Never the ralphd wheel or any source: the thin top is controller.Dockerfile.
# Every pip install (and download) runs in the pip-packages stage, from the index CI chose: the build ARG PIP_INDEX_URL
# (ci/deps_cache.py; its default is the public index), passed to pip explicitly. The image copies what that stage installed;
# the ARG is declared only there, so the image's config and history never name an index (docs/ci.md "The dependency cache").
ARG BASE
FROM ${BASE} AS pip-packages
ARG PIP_INDEX_URL=https://pypi.org/simple
COPY requirements-proto.txt /tmp/
RUN pip install --no-cache-dir -q --prefix /opt/pip-prefix --index-url "${PIP_INDEX_URL}" -r /tmp/requirements-proto.txt

FROM ${BASE}
COPY --from=pip-packages /opt/pip-prefix/ /usr/local/
RUN useradd -u 1000 -m l2 && mkdir /state && chown l2 /state
