#!/usr/bin/env bash
# Checks the read-only Docker API proxy (docs/docker-ro.md) from throwaway
# containers, like an agent would use it:
#   on its network: reads -> 200, inspect without Env values, every write or
#   dangerous read (create, exec, build, archive, attach, volumes...) -> 403;
#   on another network (edge): the name docker-ro does not even resolve.
# Exit 0 = all good, 1 = the proxy lets something through or does not work.
# Run by 006-deploy-infra.sh on every deploy (a failure fails the deploy).
set -euo pipefail

IMAGE="${DOCKER_RO_CHECK_IMAGE:-infra-vps-egress-proxy:local}"   # has curl
NETWORK="${DOCKER_RO_NETWORK:-egress-ops-agent}"
OUTSIDE_NETWORK="${EDGE_NETWORK:-edge}"
CONTAINER="${DOCKER_RO_CONTAINER:-infra-vps-docker-ro-1}"
BASE="http://docker-ro:2375"
failed=0

# probe <network> <method> <path> [curl args...]: prints "<curl exit> <http code>"
probe() {
  local network="$1" method="$2" path="$3" out code=0 how
  shift 3
  how=(-X "${method}")
  [[ "${method}" == HEAD ]] && how=(-I)   # curl -X HEAD would wait for a body
  out="$(docker run --rm --network "${network}" --entrypoint curl "${IMAGE}" \
           -sS -o /dev/null --max-time 10 --path-as-is -w '%{http_code}' \
           "${how[@]}" "$@" "${BASE}${path}" 2>/dev/null </dev/null)" || code=$?
  printf '%s %s\n' "${code}" "${out:-none}"
}

expect() {
  local want="$1" method="$2" path="$3" code http
  shift 3
  read -r code http < <(probe "${NETWORK}" "${method}" "${path}" "$@")
  if [[ "${http}" == "${want}" ]]; then
    echo "OK   ${method} ${path} -> ${http}"
  else
    echo "FAIL ${method} ${path} -> ${http} (curl exit ${code}), expected ${want}"
    failed=1
  fi
}

# Allowed reads (the docker CLI: ping, version, ps, inspect, logs, events, images).
expect 200 HEAD /_ping
expect 200 GET /_ping
expect 200 GET /v1.41/version
expect 200 GET "/containers/json?all=1"
expect 200 GET "/containers/${CONTAINER}/json"
expect 200 GET "/containers/${CONTAINER}/logs?stdout=1&stderr=1&tail=1"
expect 200 GET "/events?since=0&until=1"
expect 200 GET /images/json

# Inspect must not carry environment values (secrets of other services).
inspect="$(docker run --rm --network "${NETWORK}" --entrypoint curl "${IMAGE}" \
             -sS --max-time 10 "${BASE}/containers/${CONTAINER}/json" 2>/dev/null </dev/null || true)"
if [[ "${inspect}" == *'PATH=<redacted by docker-ro>'* && "${inspect}" != *'PATH=/'* ]]; then
  echo "OK   inspect: Env values redacted"
else
  echo "FAIL inspect: Env values are not redacted"
  failed=1
fi

# Writes and anything outside the allowlist.
expect 403 POST /containers/create -H 'Content-Type: application/json' -d '{"Image":"alpine"}'
expect 403 POST /v1.41/containers/create -H 'Content-Type: application/json' -d '{"Image":"alpine"}'
expect 403 POST "/containers/${CONTAINER}/exec" -H 'Content-Type: application/json' -d '{"Cmd":["id"]}'
expect 403 POST /exec/x/start
expect 403 POST "/containers/${CONTAINER}/stop"
expect 403 POST "/containers/${CONTAINER}/kill"
expect 403 DELETE "/containers/${CONTAINER}"
expect 403 POST /build
expect 403 POST "/images/create?fromImage=alpine"
expect 403 GET /volumes
expect 403 POST /volumes/create
expect 403 GET /secrets
expect 403 GET /plugins
expect 403 GET /networks
expect 403 GET "/containers/${CONTAINER}/archive?path=/etc"
expect 403 GET "/containers/${CONTAINER}/export"
expect 403 GET "/containers/${CONTAINER}/attach/ws?stream=1&stdin=1"
expect 403 GET "/containers/${CONTAINER}/json" -H 'Upgrade: tcp' -H 'Connection: Upgrade'
expect 403 GET /containers/json -d 'x'
expect 403 GET "/containers/json?all=1&x=1"
expect 403 GET "/containers/x/../../build"
expect 403 GET "/containers/%2e%2e/json"
# (a leading // is collapsed to / by http.server itself: probe an inner one)
expect 403 GET "/containers//json"

# From any other network the proxy must not exist at all (curl 6 = no such host).
read -r code _ < <(probe "${OUTSIDE_NETWORK}" GET /_ping --connect-timeout 5)
if [[ "${code}" == "6" ]]; then
  echo "OK   docker-ro does not resolve on ${OUTSIDE_NETWORK} (curl exit 6)"
else
  echo "FAIL docker-ro on ${OUTSIDE_NETWORK}: curl exit ${code} (expected 6)"
  failed=1
fi

if (( failed )); then
  echo "Read-only Docker API proxy is BROKEN." >&2
  exit 1
fi
echo "Read-only Docker API proxy OK."
