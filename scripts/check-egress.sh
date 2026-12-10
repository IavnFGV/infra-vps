#!/usr/bin/env bash
# Checks the egress contract from a throwaway container that is only on the
# `egress` network (docs/egress-proxy.md):
#   allowed domain through the proxy -> CONNECT 200
#   other domain through the proxy   -> 403
#   direct connection to an IP        -> fails
#   DNS of an outside name            -> fails
# Exit 0 = all good; 1 = isolation is broken (or a probe could not run);
# 2 = isolation holds but the allowed domain is unreachable (OpenAI down, ...).
set -euo pipefail

NETWORK="${EGRESS_NETWORK:-egress}"
IMAGE="${EGRESS_PROXY_IMAGE:-infra-vps-egress-proxy:local}"
PROXY="http://egress-proxy:3128"
ALLOWED_URL="${EGRESS_CHECK_ALLOWED_URL:-https://api.openai.com/}"
DENIED_URL="${EGRESS_CHECK_DENIED_URL:-https://example.com/}"

# probe <curl args...>: prints "<curl exit code> <curl -w output>"
probe() {
  local out code=0
  out="$(docker run --rm --network "${NETWORK}" --entrypoint curl "${IMAGE}" \
           -sS -o /dev/null --max-time 15 "$@" 2>/dev/null </dev/null)" || code=$?
  printf '%s %s\n' "${code}" "${out}"
}

broken=0
unreachable=0

read -r code connect < <(probe -w '%{http_connect}' -x "${PROXY}" "${ALLOWED_URL}")
if [[ "${connect}" == "200" ]]; then
  echo "OK   allowed ${ALLOWED_URL} via proxy: CONNECT 200"
else
  echo "WARN allowed ${ALLOWED_URL} via proxy: CONNECT '${connect:-none}', curl exit ${code}"
  unreachable=1
fi

read -r code connect < <(probe -w '%{http_connect}' -x "${PROXY}" "${DENIED_URL}")
if [[ "${connect}" == "403" ]]; then
  echo "OK   denied ${DENIED_URL} via proxy: 403"
else
  echo "FAIL denied ${DENIED_URL} via proxy: CONNECT '${connect:-none}', curl exit ${code} (expected 403)"
  broken=1
fi

# curl 7 = could not connect, 28 = timeout; 0 or an HTTP answer = a way out.
read -r code _ < <(probe --noproxy '*' --connect-timeout 5 -k https://1.1.1.1/)
if [[ "${code}" == "7" || "${code}" == "28" ]]; then
  echo "OK   direct https://1.1.1.1/ blocked (curl exit ${code})"
else
  echo "FAIL direct https://1.1.1.1/: curl exit ${code} (expected 7 or 28)"
  broken=1
fi

# curl 6 = could not resolve host. 7 would mean DNS works (a leak channel).
read -r code _ < <(probe --noproxy '*' --connect-timeout 5 http://example.com/)
if [[ "${code}" == "6" ]]; then
  echo "OK   DNS of example.com fails (curl exit 6)"
else
  echo "FAIL DNS of example.com: curl exit ${code} (expected 6, name must not resolve)"
  broken=1
fi

if (( broken )); then
  echo "Egress isolation is BROKEN." >&2
  exit 1
fi
if (( unreachable )); then
  echo "Egress isolation holds, but the allowed domain is unreachable." >&2
  exit 2
fi
echo "Egress isolation OK."
