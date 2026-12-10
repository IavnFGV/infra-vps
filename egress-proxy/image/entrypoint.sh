#!/bin/sh
set -eu
/usr/local/bin/allowlist-to-filter.sh \
  "${EGRESS_ALLOWLIST:-/etc/egress-proxy/allowlist.txt}" /tmp/egress-filter
exec tinyproxy -d -c /etc/tinyproxy/tinyproxy.conf
