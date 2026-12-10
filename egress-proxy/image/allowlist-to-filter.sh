#!/bin/sh
# allowlist-to-filter.sh <allowlist> <filter>
# One domain per line (# comments, blank lines ignored) -> tinyproxy ERE that
# matches the domain and all its subdomains: chatgpt.com -> ^(.*\.)?chatgpt\.com$
# Fails on an invalid line or an empty list, so a typo never opens or silently
# closes everything.
set -eu

in="$1"
out="$2"
tmp="${out}.tmp"
count=0
: > "${tmp}"

while IFS= read -r line || [ -n "${line}" ]; do
  line="${line%%#*}"
  domain="$(printf '%s' "${line}" | tr -d ' \t\r' | tr 'A-Z' 'a-z')"
  [ -n "${domain}" ] || continue
  if ! printf '%s\n' "${domain}" \
      | grep -Eq '^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$'; then
    echo "egress allowlist: invalid domain '${domain}' (plain domain, subdomains are implied)" >&2
    rm -f "${tmp}"
    exit 1
  fi
  printf '^(.*\\.)?%s$\n' "$(printf '%s' "${domain}" | sed 's/\./\\./g')" >> "${tmp}"
  count=$((count + 1))
done < "${in}"

if [ "${count}" -eq 0 ]; then
  echo "egress allowlist: ${in} has no domains" >&2
  rm -f "${tmp}"
  exit 1
fi

mv "${tmp}" "${out}"
echo "egress allowlist: ${count} domain(s) allowed"
