# l2/base-cli: the heavy layers of l2/cli (the venv with ralphd's dependencies and httpx, the account), tagged by a hash
# of this file, the requirements and the python base only. Never the wheel or any source.
# Every pip install (and download) runs in the pip-packages stage, from the index CI chose: the build ARG PIP_INDEX_URL
# (ci/deps_cache.py; its default is the public index), passed to pip explicitly. The image copies what that stage installed;
# the ARG is declared only there, so the image's config and history never name an index (docs/ci.md "The dependency cache").
ARG BASE
FROM ${BASE} AS pip-packages
ARG PIP_INDEX_URL=https://pypi.org/simple
COPY requirements-ralphd.txt /tmp/
RUN python -m venv /opt/ralphd \
 && /opt/ralphd/bin/pip install --no-cache-dir -q --index-url "${PIP_INDEX_URL}" -r /tmp/requirements-ralphd.txt httpx==0.29.0

FROM ${BASE}
COPY --from=pip-packages /opt/ralphd/ /opt/ralphd/
RUN useradd -u 1000 -m l2
