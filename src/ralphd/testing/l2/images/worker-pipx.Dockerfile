# l2/worker-pipx: the install variant "pipx". The ralphd wheel is installed by pipx into its own venv
# (``~/.local/pipx/venvs/ralphd``, apps in ``~/.local/bin``), and the worker runs the engine from there.
# The worker process itself uses the image's python and the proto requirements, as every worker does.
# On l2/base-worker-pipx (worker-pipx.base.Dockerfile); this top is the wheel and a copy, seconds on any node.
ARG BASE
FROM ${BASE}
COPY wheels/ /tmp/wheels/
COPY l2control /app/l2control
RUN pipx install --pip-args='--no-cache-dir --no-index --find-links /tmp/deps' /tmp/wheels/ralphd-*.whl \
 && /home/l2/.local/pipx/venvs/ralphd/bin/python -m ralphd.testing.mockagent launchers /opt/mockagent/bin
WORKDIR /app
ENV PYTHONUNBUFFERED=1 L2_VARIANT=pipx L2_ENGINE_BIN=/home/l2/.local/bin/ralphd-engine \
    L2_AGENT_BIN_DIR=/opt/mockagent/bin
ENTRYPOINT ["python", "-m", "l2control.worker", "--state-dir", "/state"]
