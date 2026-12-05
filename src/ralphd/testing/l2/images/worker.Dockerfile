# l2/worker: the L2 worker process, the ralphd wheel in a venv, and mockagent's launchers as
# `pi`, `claude` and `codex` (the agents the engine finds first on PATH)
ARG BASE
FROM ${BASE}
RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
COPY requirements-proto.txt requirements-ralphd.txt /tmp/
RUN pip install --no-cache-dir -q -r /tmp/requirements-proto.txt \
 && python -m venv /opt/ralphd && /opt/ralphd/bin/pip install --no-cache-dir -q -r /tmp/requirements-ralphd.txt
COPY wheels/ /tmp/wheels/
RUN /opt/ralphd/bin/pip install --no-cache-dir -q --no-deps /tmp/wheels/ralphd-*.whl \
 && mkdir -p /opt/mockagent/bin && /opt/ralphd/bin/python -m ralphd.testing.mockagent launchers /opt/mockagent/bin \
 && useradd -u 1000 -m l2 && mkdir /state && chown l2 /state
COPY l2control /app/l2control
WORKDIR /app
USER l2
ENV PYTHONUNBUFFERED=1 L2_ENGINE_BIN=/opt/ralphd/bin/ralphd-engine L2_AGENT_BIN_DIR=/opt/mockagent/bin
ENTRYPOINT ["python", "-m", "l2control.worker", "--state-dir", "/state"]
