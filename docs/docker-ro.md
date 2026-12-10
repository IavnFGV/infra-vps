# Read-only Docker API (`docker-ro`)

The server agent (IavnFGV/ops-agent) needs to see containers: `docker ps`,
`logs`, `inspect`, events. `docker.sock` or the `docker` group would make it
root on the host (`docker run -v /:/host`), and the agent reads text that
strangers write (SSH user names, nginx URLs), so prompt injection is real.
It therefore talks to `docker-ro`, a small proxy in the infra stack that
holds the socket and lets through only reads.

## Address and network

| what | value |
| --- | --- |
| service | `docker-ro` in `docker-compose.yml` (container `infra-vps-docker-ro-1`) |
| image | `infra-vps-docker-ro:local` (`docker-ro/image/`: Alpine + stdlib Python, one file) |
| network | `egress-ops-agent` only (internal, profile `ops-agent` of `config/egress.yml`); `DOCKER_RO_NETWORK` in `.env` overrides |
| address inside that network | `tcp://docker-ro:2375` (plain HTTP) |
| socket | `/var/run/docker.sock` bind-mounted read-only; user `nobody` + the socket's group (`DOCKER_GID` in `.env`, set by `006-deploy-infra.sh`) |

The proxy is not on the compose default network or `edge`: it has no route
to the internet and from any other network the name does not resolve. It
does not weaken the egress contract of `egress-ops-agent`: it cannot open
outside connections (pulls are POST and refused), and `check-egress.sh` still
runs on that network. A read-only bind mount does not stop `connect()` on a
socket: the protection is the allowlist, not the mount flag.

Client side (ops-agent `docker-compose.yml`):

```yaml
environment:
  DOCKER_HOST: tcp://docker-ro:2375
  DOCKER_CONFIG: /tmp/.docker     # read-only root fs
networks: [egress-ops-agent]      # nothing else
```

`NO_PROXY` must not route `docker-ro` through `egress-proxy` (the docker CLI
honours `HTTP_PROXY`): add `docker-ro` to `NO_PROXY`.

## What passes

Only these, optionally with an API version prefix (`/v1.57/...`); everything
else gets `403 {"message": "docker-ro: ..."}` (the docker CLI shows it as
`Error response from daemon: docker-ro: ...`):

| request | docker CLI | note |
| --- | --- | --- |
| `GET`/`HEAD /_ping`, `GET /version`, `GET /info` | version negotiation, `docker version/info` | |
| `GET /containers/json` | `docker ps` | |
| `GET /containers/<name>/json` | `docker inspect`, also used by `logs` | `Config.Env` values replaced by `<redacted by docker-ro>` |
| `GET /containers/<name>/logs` | `docker logs [-f]` | streamed |
| `GET /events` | `docker events` | streamed |
| `GET /images/json`, `GET /images/<ref>/json` | `docker images`, `docker image inspect` | image `Env` redacted |

Also refused: any method but GET/HEAD, any request body, `Upgrade` /
`Connection: Upgrade` (attach, exec hijack), query keys not listed for the
endpoint (the query is re-encoded), `%`, `\`, `..`, `.` and `//` in the
path, absolute-form targets. (A leading `//` is collapsed to `/` by Python's
`http.server` before the filter: `//containers/json` is just `/containers/json`.) The upstream request is built from scratch: no
client header (e.g. `X-Registry-Auth`) reaches Docker.

Why our own proxy and not `tecnativa/docker-socket-proxy`: it allows whole
sections (`CONTAINERS=1` = every GET under `/containers`), which includes
`GET /containers/<id>/archive` and `/export` (read any file of any container:
`auth.json`, `.env`), `GET /containers/<id>/attach/ws` (a websocket that
writes to the container's stdin) and unredacted inspect (decrypted secrets
of every service are in their `Env`). Body rewriting needs code anyway, and
200 lines of stdlib Python are easier to audit than haproxy config. A built
image also stays "ours" in the security report (compose label,
`infra-vps.fix=github-workflow`, `SECURITY_REFRESH`, weekly rebuild,
Dependabot for the Alpine base).

What it does not hide: container logs (that is the point) and the rest of
inspect (command line, labels, mounts). Secrets must not be passed on the
command line.

## Decision log

stdout of the container, json-file 5 x 10 MB, one line per request:

```text
2026-12-11T00:18:41Z allow 172.22.0.3 GET '/v1.57/containers/json' -> 200
2026-12-11T00:18:42Z deny  172.22.0.3 POST '/v1.57/containers/create': POST /containers/create is not an allowed endpoint
```

```bash
cd /workspaces/infra-vps && docker compose logs --since 24h docker-ro | grep ' deny '
```

The health check does not send HTTP (it would add a line every 30 s): it
connects to the port and to the socket.

## Checked on every deploy

`006-deploy-infra.sh` builds the image with the rest (`SECURITY_REFRESH`),
starts it after the egress proxies and runs `scripts/check-docker-ro.sh`
from throwaway containers: reads on `egress-ops-agent` -> 200, inspect
without Env values, 23 forbidden requests (create, exec, stop, kill, delete,
build, pull, volumes, secrets, plugins, networks, archive, export,
attach/ws, Upgrade header, body, unknown query key, `..`, `%2e%2e`, `//` inside the path)
-> 403, and the name does not resolve on `edge`. Any failure fails the
deploy. Tests: `tests/test_docker_ro.py` (filter, redaction, end-to-end
against a fake Docker on a unix socket), `tests/test_deploy_infra.py`.

## Another consumer

The proxy is on one network. A second service that needs read-only Docker
gets its own decision (another `docker-ro-<profile>` service on its profile's
network), never a shared network: the agent networks must not see each other.
