# l2/worker-pipuser: the install variant "pip --user" under a hostile $HOME, on the Python floor
# (3.11). The system interpreter is not a venv, so ``pip install --user`` puts ralphd under
# ``$HOME/.local``, and nothing sets PYTHONUSERBASE: $HOME alone decides where ralphd imports from.
# The home is populated before the install, as scripts/host_like_dev_layout.sh populates its own: an
# ambient ~/.pi/agent/models.json declaring a provider nothing in the run names. The engine runs with
# that $HOME (L2_ENGINE_HOME), so an engine that read or rewrote the ambient file would show. (The
# engine rebuilds ~/.pi/agent/skills at startup by design, so no skill is placed here.)
ARG BASE
FROM ${BASE}
RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
COPY requirements-proto.txt requirements-ralphd.txt /tmp/
RUN pip install --no-cache-dir -q -r /tmp/requirements-proto.txt \
 && useradd -u 1000 -m l2 && mkdir /state /opt/mockagent && chown l2 /state /opt/mockagent
USER l2
ENV HOME=/home/l2
RUN pip install --user --no-cache-dir -q -r /tmp/requirements-ralphd.txt
COPY wheels/ /tmp/wheels/
COPY l2control /app/l2control
RUN mkdir -p ~/.pi/agent \
 && printf '%s\n' '{"providers": {"l2-pipuser-decoy-provider": {"baseUrl": "https://example.invalid/decoy", "apiKey": "no-fixture-should-ever-read-this-value"}}}' > ~/.pi/agent/models.json \
 && pip install --user --no-cache-dir -q --no-deps /tmp/wheels/ralphd-*.whl \
 && python -m ralphd.testing.mockagent launchers /opt/mockagent/bin
WORKDIR /app
ENV PATH=/home/l2/.local/bin:$PATH PYTHONUNBUFFERED=1 L2_VARIANT=pipuser \
    L2_ENGINE_BIN=/home/l2/.local/bin/ralphd-engine L2_ENGINE_HOME=/home/l2 \
    L2_AGENT_BIN_DIR=/opt/mockagent/bin
ENTRYPOINT ["python", "-m", "l2control.worker", "--state-dir", "/state"]
