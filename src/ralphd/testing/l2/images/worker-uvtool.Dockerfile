# l2/worker-uvtool: the install variant "uv tool", on the newest supported Python (3.14). The ralphd
# wheel is installed by ``uv tool install`` into its own environment (``~/.local/share/uv/tools/ralphd``,
# apps in ``~/.local/bin``) from the image's own interpreter (uv is told never to download one), and
# the worker runs the engine from there. The worker process itself uses the image's python and the
# proto requirements, as every worker does.
# On l2/base-worker-uvtool (worker-uvtool.base.Dockerfile); this top is the wheel and a copy, seconds on any node.
ARG BASE
FROM ${BASE}
COPY wheels/ /tmp/wheels/
COPY l2control /app/l2control
RUN uv tool install --no-index --find-links /tmp/deps --python /usr/local/bin/python3.14 /tmp/wheels/ralphd-*.whl \
 && /home/l2/.local/share/uv/tools/ralphd/bin/python -m ralphd.testing.mockagent launchers /opt/mockagent/bin
WORKDIR /app
ENV PYTHONUNBUFFERED=1 L2_VARIANT=uvtool L2_ENGINE_BIN=/home/l2/.local/bin/ralphd-engine \
    L2_AGENT_BIN_DIR=/opt/mockagent/bin
ENTRYPOINT ["python", "-m", "l2control.worker", "--state-dir", "/state"]
