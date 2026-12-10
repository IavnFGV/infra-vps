# Read-only Docker API proxy for the server agent (docs/docker-ro.md):
# stdlib Python, allows only GET of a few endpoints, redacts Env from inspect.
# Rebuilt on every infra deploy and weekly (.github/workflows/deploy.yml);
# the Alpine base is bumped by Dependabot.
FROM alpine:3.25.0

# Changes on every build (006-deploy-infra.sh), so the build cache never hides a fix.
ARG SECURITY_REFRESH=0
RUN apk upgrade --no-cache \
    && apk add --no-cache python3

COPY docker-ro.py /usr/local/bin/docker-ro.py

# nobody; the compose service adds the gid of /var/run/docker.sock (DOCKER_GID).
USER 65534:65534
EXPOSE 2375
# Listening port + connectable socket, without an HTTP request (every request
# is a line in the decision log).
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD ["python3", "/usr/local/bin/docker-ro.py", "health"]
ENTRYPOINT ["python3", "-u", "/usr/local/bin/docker-ro.py", "serve"]
