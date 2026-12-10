#!/bin/sh
# EGRESS_DOMAINS: space-separated domains of this proxy's profile, set by the
# compose file generated from config/egress.yml (scripts/egress-profiles.py).
set -euf  # -f: no globbing of EGRESS_DOMAINS
printf '%s\n' ${EGRESS_DOMAINS:-} > /tmp/egress-allowlist.txt
/usr/local/bin/allowlist-to-filter.sh /tmp/egress-allowlist.txt /tmp/egress-filter
exec tinyproxy -d -c /etc/tinyproxy/tinyproxy.conf
