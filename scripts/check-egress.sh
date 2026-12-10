#!/usr/bin/env bash
# Checks the egress contract of every profile in config/egress.yml from a
# throwaway container that is only on the profile's network
# (docs/egress-proxy.md):
#   own domain through the proxy             -> CONNECT 200
#   a domain of another profile via proxy    -> 403
#   example.com through the proxy            -> 403
#   direct connection to an IP                -> fails
#   DNS of an outside name                    -> fails
# Exit 0 = all good; 1 = isolation is broken (or a probe could not run);
# 2 = isolation holds but an allowed domain is unreachable (OpenAI down, ...).
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="${EGRESS_PROXY_IMAGE:-infra-vps-egress-proxy:local}"
# Same alias on every profile's network (scripts/egress-profiles.py).
PROXY="http://egress-proxy:3128"
DENIED_URL="${EGRESS_CHECK_DENIED_URL:-https://example.com/}"

# probe <network> <curl args...>: prints "<curl exit code> <curl -w output>"
probe() {
  local network="$1" out code=0
  shift
  out="$(docker run --rm --network "${network}" --entrypoint curl "${IMAGE}" \
           -sS -o /dev/null --max-time 15 "$@" 2>/dev/null </dev/null)" || code=$?
  printf '%s %s\n' "${code}" "${out}"
}

# expect_denied <network> <tag> <url>: the proxy must answer 403.
expect_denied() {
  local code connect
  read -r code connect < <(probe "$1" -w '%{http_connect}' -x "${PROXY}" "$3")
  if [[ "${connect}" == "403" ]]; then
    echo "OK   [$2] ${3} via proxy: 403"
  else
    echo "FAIL [$2] ${3} via proxy: CONNECT '${connect:-none}', curl exit ${code} (expected 403)"
    broken=1
  fi
}

profiles="$(python3 "${ROOT_DIR}/scripts/egress-profiles.py" \
  --config "${EGRESS_CONFIG:-${ROOT_DIR}/config/egress.yml}" list)"

broken=0
unreachable=0

while IFS=$'\t' read -r profile network _service own foreign; do
  tag="${profile} on ${network}"

  read -r code connect < <(probe "${network}" -w '%{http_connect}' -x "${PROXY}" "https://${own}/")
  if [[ "${connect}" == "200" ]]; then
    echo "OK   [${tag}] own https://${own}/ via proxy: CONNECT 200"
  else
    echo "WARN [${tag}] own https://${own}/ via proxy: CONNECT '${connect:-none}', curl exit ${code}"
    unreachable=1
  fi

  if [[ "${foreign}" != "-" ]]; then
    expect_denied "${network}" "${tag}" "https://${foreign}/"
  fi
  expect_denied "${network}" "${tag}" "${DENIED_URL}"

  # curl 7 = could not connect, 28 = timeout; 0 or an HTTP answer = a way out.
  read -r code _ < <(probe "${network}" --noproxy '*' --connect-timeout 5 -k https://1.1.1.1/)
  if [[ "${code}" == "7" || "${code}" == "28" ]]; then
    echo "OK   [${tag}] direct https://1.1.1.1/ blocked (curl exit ${code})"
  else
    echo "FAIL [${tag}] direct https://1.1.1.1/: curl exit ${code} (expected 7 or 28)"
    broken=1
  fi

  # curl 6 = could not resolve host. 7 would mean DNS works (a leak channel).
  read -r code _ < <(probe "${network}" --noproxy '*' --connect-timeout 5 http://example.com/)
  if [[ "${code}" == "6" ]]; then
    echo "OK   [${tag}] DNS of example.com fails (curl exit 6)"
  else
    echo "FAIL [${tag}] DNS of example.com: curl exit ${code} (expected 6, name must not resolve)"
    broken=1
  fi
done <<< "${profiles}"

if (( broken )); then
  echo "Egress isolation is BROKEN." >&2
  exit 1
fi
if (( unreachable )); then
  echo "Egress isolation holds, but an allowed domain is unreachable." >&2
  exit 2
fi
echo "Egress isolation OK."
