# l2/worker: the L2 worker process, the ralphd wheel in a venv, and mockagent's launchers as
# `pi`, `claude` and `codex` (the agents the engine finds first on PATH), on l2/base-worker (worker.base.Dockerfile).
# Thin: the wheel without dependencies and a copy, so building it on any node takes seconds.
ARG BASE
FROM ${BASE}
COPY wheels/ /tmp/wheels/
RUN /opt/ralphd/bin/pip install --no-cache-dir -q --no-deps /tmp/wheels/ralphd-*.whl \
 && mkdir -p /opt/mockagent/bin && /opt/ralphd/bin/python -m ralphd.testing.mockagent launchers /opt/mockagent/bin
COPY l2control /app/l2control
WORKDIR /app
USER l2
ENV PYTHONUNBUFFERED=1 L2_ENGINE_BIN=/opt/ralphd/bin/ralphd-engine L2_AGENT_BIN_DIR=/opt/mockagent/bin
ENTRYPOINT ["python", "-m", "l2control.worker", "--state-dir", "/state"]
