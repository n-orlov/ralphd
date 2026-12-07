# l2/base-worker-jobimage: the heavy layers of l2/worker-jobimage (git, the requirements, the job image's account and
# directories), tagged by a hash of this file, the requirements and the python base only. Never the wheel or any source.
# Every pip install (and download) runs in the pip-packages stage, from the index CI chose: the build ARG PIP_INDEX_URL
# (ci/deps_cache.py; its default is the public index), passed to pip explicitly. The image copies what that stage installed;
# the ARG is declared only there, so the image's config and history never name an index (docs/ci.md "The dependency cache").
ARG BASE
FROM ${BASE} AS pip-packages
ARG PIP_INDEX_URL=https://pypi.org/simple
COPY requirements-proto.txt requirements-ralphd.txt /tmp/
RUN pip install --no-cache-dir -q --prefix /opt/pip-prefix --index-url "${PIP_INDEX_URL}" \
      -r /tmp/requirements-proto.txt -r /tmp/requirements-ralphd.txt

FROM ${BASE}
RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
COPY --from=pip-packages /opt/pip-prefix/ /usr/local/
RUN useradd -m -u 1000 -s /bin/bash agent \
 && mkdir -p /state /workspace /run/ralphd /config /opt/mockagent \
 && chown -R agent:agent /state /workspace /run/ralphd /home/agent /opt/mockagent
