# l2/controller: the L2 controller (a copy of control/, see l2control/), on l2/base-controller (its heavy layers,
# controller.base.Dockerfile). Thin: a copy, so building it on any node takes seconds.
ARG BASE
FROM ${BASE}
COPY l2control /app/l2control
WORKDIR /app
USER l2
ENV PROTO_HOST=0.0.0.0 PYTHONUNBUFFERED=1
EXPOSE 8000
ENTRYPOINT ["python", "-m", "l2control.controller", "--db", "/state/ctl.db", "--port", "8000"]
