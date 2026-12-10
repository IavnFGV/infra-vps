# Egress proxy for isolated containers (internal networks `egress*`):
# tinyproxy that lets out only the hosts of one profile of config/egress.yml
# (one container per profile, domains in EGRESS_DOMAINS).
# Contract: docs/egress-proxy.md. Rebuilt on every infra deploy and weekly
# (.github/workflows/deploy.yml) to pick up Alpine security fixes.
FROM alpine:3.25.0

# Changes on every build (006-deploy-infra.sh), so the build cache never hides a fix.
ARG SECURITY_REFRESH=0
RUN apk upgrade --no-cache \
    && apk add --no-cache tinyproxy curl
# curl: probes of scripts/check-egress.sh (run from this image).

COPY tinyproxy.conf /etc/tinyproxy/tinyproxy.conf
COPY allowlist-to-filter.sh entrypoint.sh /usr/local/bin/

# Port 3128 needs no root; the filter is generated into /tmp at start.
USER tinyproxy
EXPOSE 3128
# Listening socket on 3128 (0x0C38, state 0A = LISTEN). A request to the
# proxy would put a deny line into the decision log every 30 s.
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD awk '$2 ~ /:0C38$/ && $4 == "0A" {f=1} END {exit !f}' /proc/net/tcp /proc/net/tcp6
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
