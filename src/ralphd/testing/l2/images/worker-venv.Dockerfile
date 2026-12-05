# l2/worker-venv: the install variant "plain venv" (``python -m venv`` and ``pip install`` of the
# wheel, nothing else), as an operator who keeps ralphd in a project venv has it, on Python 3.13. The
# venv is the user's own, under ``$HOME``, and the engine runs from it. The worker process itself uses
# the image's python and the proto requirements, as every worker does.
ARG BASE
FROM ${BASE}
RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
COPY requirements-proto.txt requirements-ralphd.txt /tmp/
RUN pip install --no-cache-dir -q -r /tmp/requirements-proto.txt \
 && useradd -u 1000 -m l2 && mkdir /state /opt/mockagent && chown l2 /state /opt/mockagent
USER l2
RUN python -m venv /home/l2/ralphd-venv \
 && /home/l2/ralphd-venv/bin/pip install --no-cache-dir -q -r /tmp/requirements-ralphd.txt
COPY wheels/ /tmp/wheels/
COPY l2control /app/l2control
RUN /home/l2/ralphd-venv/bin/pip install --no-cache-dir -q --no-deps /tmp/wheels/ralphd-*.whl \
 && /home/l2/ralphd-venv/bin/python -m ralphd.testing.mockagent launchers /opt/mockagent/bin
WORKDIR /app
ENV PYTHONUNBUFFERED=1 L2_VARIANT=venv L2_ENGINE_BIN=/home/l2/ralphd-venv/bin/ralphd-engine \
    L2_AGENT_BIN_DIR=/opt/mockagent/bin
ENTRYPOINT ["python", "-m", "l2control.worker", "--state-dir", "/state"]
