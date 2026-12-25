# l2/dist-worker: the distributed worker (python -m ralphd.dist.worker) with its launcher and fake engine, on
# l2/base-worker (worker.base.Dockerfile): installed into the system interpreter, which already holds websockets,
# not the base's ralphd venv. Thin: the wheel without dependencies. The scenario gives the command.
ARG BASE
FROM ${BASE}
COPY wheels/ /tmp/wheels/
RUN pip install --no-cache-dir -q --no-deps /tmp/wheels/ralphd-*.whl
WORKDIR /state
USER l2
ENV PYTHONUNBUFFERED=1
