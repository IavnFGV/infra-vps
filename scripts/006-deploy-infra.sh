#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"

ENV_FILE="${ROOT_DIR}/.env"

resolve_certbot_runtime_ids() {
  local certbot_user="${CERTBOT_USER:-deploy}"

  if [[ -n "${CERTBOT_UID:-}" && -n "${CERTBOT_GID:-}" ]]; then
    return 0
  fi

  if id -u "${certbot_user}" >/dev/null 2>&1; then
    CERTBOT_UID="${CERTBOT_UID:-$(id -u "${certbot_user}")}"
    CERTBOT_GID="${CERTBOT_GID:-$(id -g "${certbot_user}")}"
    export CERTBOT_UID CERTBOT_GID
    return 0
  fi

  CERTBOT_UID="${CERTBOT_UID:-$(id -u)}"
  CERTBOT_GID="${CERTBOT_GID:-$(id -g)}"
  export CERTBOT_UID CERTBOT_GID
}

ensure_env_file() {
  if [[ -f "${ENV_FILE}" ]]; then
    return 0
  fi

  if [[ -f "${ROOT_DIR}/.env.example" ]]; then
    cp "${ROOT_DIR}/.env.example" "${ENV_FILE}"
    return 0
  fi

  touch "${ENV_FILE}"
}

set_env_value() {
  local key="$1"
  local value="$2"

  if grep -q "^${key}=" "${ENV_FILE}" 2>/dev/null; then
    sed -i "s|^${key}=.*|${key}=${value}|" "${ENV_FILE}"
  else
    printf '%s=%s\n' "${key}" "${value}" >> "${ENV_FILE}"
  fi
}

persist_certbot_runtime_ids() {
  ensure_env_file
  set_env_value "CERTBOT_UID" "${CERTBOT_UID}"
  set_env_value "CERTBOT_GID" "${CERTBOT_GID}"
}

# The egress proxies (one per profile of config/egress.yml) live in a compose
# file generated here; COMPOSE_FILE in .env makes every `docker compose` in
# this directory (deploy, cert renewals, by hand) see both files.
EGRESS_COMPOSE_FILE="docker-compose.egress.yml"
generate_egress_compose() {
  python3 ./scripts/egress-profiles.py compose "${EGRESS_COMPOSE_FILE}"
  ensure_env_file
  set_env_value "COMPOSE_FILE" "docker-compose.yml:${EGRESS_COMPOSE_FILE}"
}

# docker-ro (read-only Docker API, docs/docker-ro.md) runs as nobody plus the
# group that owns docker.sock; its gid differs per host.
persist_docker_gid() {
  local gid="${DOCKER_GID:-$(stat -c %g /var/run/docker.sock 2>/dev/null || true)}"
  if [[ -z "${gid}" ]]; then
    echo "Cannot determine the group of /var/run/docker.sock (set DOCKER_GID)." >&2
    exit 1
  fi
  ensure_env_file
  set_env_value "DOCKER_GID" "${gid}"
}

resolve_certbot_runtime_ids
persist_certbot_runtime_ids
persist_docker_gid

echo "Using certbot runtime UID:GID ${CERTBOT_UID}:${CERTBOT_GID}"
./scripts/init-edge-network.sh "${EDGE_NETWORK:-edge}"
# Fails on a typo in config/egress.yml before anything changes.
generate_egress_compose
egress_profiles=()
egress_services=()
while IFS=$'\t' read -r profile network service _; do
  ./scripts/init-egress-network.sh "${network}" "${profile}"
  egress_profiles+=("${profile}")
  egress_services+=("${service}")
done < <(python3 ./scripts/egress-profiles.py list)
docker compose config --quiet
docker compose pull certbot
# All egress proxies share one image: building one service builds it for all.
docker compose build --pull --build-arg SECURITY_REFRESH="$(date -u +%Y%m%dT%H%M%S)" nginx "${egress_services[0]}" docker-ro
docker compose run --rm --no-deps --interactive=false nginx nginx -t </dev/null
docker compose up -d nginx
./scripts/check-nginx.sh

./scripts/prune-egress-profiles.sh "${egress_profiles[@]}"
docker compose up -d --wait "${egress_services[@]}" </dev/null
# Broken isolation fails the deploy; an unreachable allowed domain (exit 2,
# e.g. OpenAI is down) only warns.
egress_status=0
./scripts/check-egress.sh || egress_status=$?
if (( egress_status == 2 )); then
  echo "WARNING: egress isolation holds, but the allowed test domain is unreachable."
elif (( egress_status != 0 )); then
  exit "${egress_status}"
fi

# Read-only Docker API on the agent's network (needs the egress network and
# the egress image for its probes). A write that gets through fails the deploy.
docker compose up -d --wait docker-ro </dev/null
./scripts/check-docker-ro.sh

# Other stacks (e.g. Dockge ones) may use the same locally built nginx image;
# recreate them so they run the fresh build too.
NGINX_IMAGE="infra-vps-nginx:local"
docker ps -q \
  | xargs -r docker inspect --format '{{.Config.Image}}	{{index .Config.Labels "com.docker.compose.project"}}	{{index .Config.Labels "com.docker.compose.project.working_dir"}}' \
  | awk -F'\t' -v img="${NGINX_IMAGE}" '$1 == img && $2 != "infra-vps" && $3 != "" {print $3}' \
  | sort -u \
  | while IFS= read -r stack_dir; do
      echo "Recreating ${stack_dir} on the fresh ${NGINX_IMAGE}"
      (cd "${stack_dir}" && docker compose up -d --wait </dev/null)
    done

echo "Infra stack is up."
