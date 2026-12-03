# l2/controller: the L2 controller (a copy of control/, see l2control/)
ARG BASE
FROM ${BASE}
COPY requirements-proto.txt /tmp/
RUN pip install --no-cache-dir -q -r /tmp/requirements-proto.txt \
 && useradd -u 1000 -m l2 && mkdir /state && chown l2 /state
COPY l2control /app/l2control
WORKDIR /app
USER l2
ENV PROTO_HOST=0.0.0.0 PYTHONUNBUFFERED=1
EXPOSE 8000
ENTRYPOINT ["python", "-m", "l2control.controller", "--db", "/state/ctl.db", "--port", "8000"]
