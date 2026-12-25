# l2/tlsproxy: Caddy ending TLS in front of TLSPROXY_UPSTREAM (host:port), for the distributed
# TLS scenario. Its root certificate is /data/caddy/pki/authorities/local/root.crt.
ARG BASE
FROM ${BASE}
COPY tlsproxy.Caddyfile /etc/caddy/Caddyfile
