# l2/base-worker-pipuser: the heavy layers of l2/worker-pipuser (git, the requirements, the account, the hostile $HOME's
# decoy models.json, ralphd's dependencies in the user site), tagged by a hash of this file, the requirements and the
# python base only. Never the wheel or any source.
ARG BASE
FROM ${BASE}
RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
COPY requirements-proto.txt requirements-ralphd.txt /tmp/
RUN pip install --no-cache-dir -q -r /tmp/requirements-proto.txt \
 && useradd -u 1000 -m l2 && mkdir /state /opt/mockagent && chown l2 /state /opt/mockagent
USER l2
ENV HOME=/home/l2
RUN pip install --user --no-cache-dir -q -r /tmp/requirements-ralphd.txt \
 && mkdir -p ~/.pi/agent \
 && printf '%s\n' '{"providers": {"l2-pipuser-decoy-provider": {"baseUrl": "https://example.invalid/decoy", "apiKey": "no-fixture-should-ever-read-this-value"}}}' > ~/.pi/agent/models.json
