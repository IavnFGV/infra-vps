#!/usr/bin/env bash
# Creates the internal Docker network for isolated containers (no route to
# the internet; the only way out is its profile's egress-proxy).
#   init-egress-network.sh <network> [profile]
# A new network is labelled infra-vps.egress-profile=<profile>, so the deploy
# can find networks of profiles removed from config/egress.yml
# (prune-egress-profiles.sh). See docs/egress-proxy.md.
set -euo pipefail

NETWORK_NAME="${1:?usage: init-egress-network.sh <network> [profile]}"
PROFILE="${2:-}"
label_args=()
if [[ -n "${PROFILE}" ]]; then
  label_args=(--label "infra-vps.egress-profile=${PROFILE}")
fi

if internal="$(docker network inspect --format '{{.Internal}}' "${NETWORK_NAME}" 2>/dev/null)"; then
  if [[ "${internal}" != "true" ]]; then
    echo "Docker network '${NETWORK_NAME}' exists but is not internal: containers on it reach the internet directly." >&2
    echo "Remove it (docker network rm ${NETWORK_NAME}, after detaching its containers) and deploy again." >&2
    exit 1
  fi
  echo "Docker network '${NETWORK_NAME}' already exists (internal)."
else
  docker network create --internal "${label_args[@]}" "${NETWORK_NAME}"
  echo "Docker network '${NETWORK_NAME}' created (internal)."
fi
