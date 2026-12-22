# l2/dist-controller: the distributed controller (python -m ralphd.dist.controller) and its admin client, on
# l2/base-controller (controller.base.Dockerfile), whose system interpreter already holds websockets.
# Thin: the wheel without dependencies, so building it on any node takes seconds. The scenario gives the command.
ARG BASE
FROM ${BASE}
COPY wheels/ /tmp/wheels/
RUN pip install --no-cache-dir -q --no-deps /tmp/wheels/ralphd-*.whl
WORKDIR /state
USER l2
ENV PYTHONUNBUFFERED=1
