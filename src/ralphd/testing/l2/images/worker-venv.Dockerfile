# l2/worker-venv: the install variant "plain venv" (``python -m venv`` and ``pip install`` of the
# wheel, nothing else), as an operator who keeps ralphd in a project venv has it, on Python 3.13. The
# venv is the user's own, under ``$HOME``, and the engine runs from it. The worker process itself uses
# the image's python and the proto requirements, as every worker does.
# On l2/base-worker-venv (worker-venv.base.Dockerfile); this top is the wheel and a copy, seconds on any node.
ARG BASE
FROM ${BASE}
COPY wheels/ /tmp/wheels/
COPY l2control /app/l2control
RUN /home/l2/ralphd-venv/bin/pip install --no-cache-dir -q --no-deps /tmp/wheels/ralphd-*.whl \
 && /home/l2/ralphd-venv/bin/python -m ralphd.testing.mockagent launchers /opt/mockagent/bin
WORKDIR /app
ENV PYTHONUNBUFFERED=1 L2_VARIANT=venv L2_ENGINE_BIN=/home/l2/ralphd-venv/bin/ralphd-engine \
    L2_AGENT_BIN_DIR=/opt/mockagent/bin
ENTRYPOINT ["python", "-m", "l2control.worker", "--state-dir", "/state"]
