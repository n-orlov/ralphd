# l2/worker-pipx: the install variant "pipx". The ralphd wheel is installed by pipx into its own venv
# (``~/.local/pipx/venvs/ralphd``, apps in ``~/.local/bin``), and the worker runs the engine from there.
# The worker process itself uses the image's python and the proto requirements, as every worker does.
ARG BASE
FROM ${BASE}
RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
COPY requirements-proto.txt requirements-ralphd.txt /tmp/
RUN pip install --no-cache-dir -q -r /tmp/requirements-proto.txt pipx==1.8.0 \
 && useradd -u 1000 -m l2 && mkdir /state /opt/mockagent && chown l2 /state /opt/mockagent
RUN pip download --no-cache-dir -q -r /tmp/requirements-ralphd.txt -d /tmp/deps
COPY wheels/ /tmp/wheels/
COPY l2control /app/l2control
USER l2
ENV PIPX_HOME=/home/l2/.local/pipx PIPX_BIN_DIR=/home/l2/.local/bin \
    PATH=/home/l2/.local/bin:$PATH
RUN pipx install --pip-args='--no-cache-dir --no-index --find-links /tmp/deps' /tmp/wheels/ralphd-*.whl \
 && /home/l2/.local/pipx/venvs/ralphd/bin/python -m ralphd.testing.mockagent launchers /opt/mockagent/bin
WORKDIR /app
ENV PYTHONUNBUFFERED=1 L2_VARIANT=pipx L2_ENGINE_BIN=/home/l2/.local/bin/ralphd-engine \
    L2_AGENT_BIN_DIR=/opt/mockagent/bin
ENTRYPOINT ["python", "-m", "l2control.worker", "--state-dir", "/state"]
