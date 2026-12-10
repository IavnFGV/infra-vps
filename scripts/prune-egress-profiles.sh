#!/usr/bin/env bash
# prune-egress-profiles.sh <profile>...
# Removes what is left of egress profiles that are no longer in
# config/egress.yml (docs/egress-proxy.md):
#   - proxy containers labelled infra-vps.egress-profile=<removed profile>
#     are removed (the profile's network then has no way out at all);
#   - networks with that label are removed if nothing is attached, otherwise
#     kept with a warning (the attached services must move first).
# A network without the label (e.g. the pre-profile `egress`) is never touched.
set -euo pipefail

LABEL="infra-vps.egress-profile"
declare -A keep=()
for profile in "$@"; do
  keep["${profile}"]=1
done

while IFS=$'\t' read -r id profile name; do
  [[ -n "${id}" && -z "${keep[${profile}]:-}" ]] || continue
  echo "Egress profile '${profile}' is gone from config/egress.yml: removing its proxy ${name}"
  docker rm -f "${id}" >/dev/null
done < <(docker ps -a --filter "label=${LABEL}" --format "{{.ID}}	{{.Label \"${LABEL}\"}}	{{.Names}}")

while IFS=$'\t' read -r network profile; do
  [[ -n "${network}" && -z "${keep[${profile}]:-}" ]] || continue
  attached="$(docker network inspect --format '{{range .Containers}}{{.Name}} {{end}}' "${network}")"
  if [[ -n "${attached// /}" ]]; then
    echo "WARNING: egress profile '${profile}' is gone, but network ${network} still has: ${attached}(kept; it has no proxy now)"
  else
    echo "Egress profile '${profile}' is gone: removing its network ${network}"
    docker network rm "${network}" >/dev/null
  fi
done < <(docker network ls --filter "label=${LABEL}" --format "{{.Name}}	{{.Label \"${LABEL}\"}}")
