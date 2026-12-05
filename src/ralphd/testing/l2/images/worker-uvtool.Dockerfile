# l2/worker-uvtool: the install variant "uv tool", on the newest supported Python (3.14). The ralphd
# wheel is installed by ``uv tool install`` into its own environment (``~/.local/share/uv/tools/ralphd``,
# apps in ``~/.local/bin``) from the image's own interpreter (uv is told never to download one), and
# the worker runs the engine from there. The worker process itself uses the image's python and the
# proto requirements, as every worker does.
ARG BASE
FROM ${BASE}
RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
COPY requirements-proto.txt requirements-ralphd.txt /tmp/
RUN pip install --no-cache-dir -q -r /tmp/requirements-proto.txt uv==0.13.12 \
 && useradd -u 1000 -m l2 && mkdir /state /opt/mockagent && chown l2 /state /opt/mockagent
RUN pip download --no-cache-dir -q -r /tmp/requirements-ralphd.txt -d /tmp/deps
COPY wheels/ /tmp/wheels/
COPY l2control /app/l2control
USER l2
ENV UV_TOOL_DIR=/home/l2/.local/share/uv/tools UV_TOOL_BIN_DIR=/home/l2/.local/bin \
    UV_PYTHON_DOWNLOADS=never UV_NO_CACHE=1 PATH=/home/l2/.local/bin:$PATH
RUN uv tool install --no-index --find-links /tmp/deps --python /usr/local/bin/python3.14 /tmp/wheels/ralphd-*.whl \
 && /home/l2/.local/share/uv/tools/ralphd/bin/python -m ralphd.testing.mockagent launchers /opt/mockagent/bin
WORKDIR /app
ENV PYTHONUNBUFFERED=1 L2_VARIANT=uvtool L2_ENGINE_BIN=/home/l2/.local/bin/ralphd-engine \
    L2_AGENT_BIN_DIR=/opt/mockagent/bin
ENTRYPOINT ["python", "-m", "l2control.worker", "--state-dir", "/state"]
