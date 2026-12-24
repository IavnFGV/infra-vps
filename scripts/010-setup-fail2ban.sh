#!/usr/bin/env bash
set -euo pipefail

# fail2ban on the host: sshd, and nginx (in Docker) via the DOCKER-USER chain.
# Idempotent; part of the bootstrap sequence and run by every infra deploy, so
# a new server gets it without extra steps. Details: docs/fail2ban.md.
#
# The sshd jail reads the journal (backend=systemd). OpenSSH >= 9.8 logs
# failed logins from the `sshd-session` process; journalmatch lists it
# explicitly (as the upstream filter does) so the jail does not depend on how
# ssh is started (ssh.service or socket activation). Our file is *.local, read
# after Ubuntu's jail.d/defaults-debian.conf.
#
# Options (environment):
#   FAIL2BAN_IGNOREIP   extra addresses/CIDRs never banned (space separated)
#   VPN_SUBNET          WireGuard subnet, never banned (default 10.0.0.0/24)
#   SERVER_IPS          the server's own addresses, never banned (default: the
#                       global addresses of the default-route interface)
#   --print-config         print the jail file and exit (no root needed; tests)
#   --print-filter <name>  print filter infra-vps-<name> (nginx-scan, nginx-4xx)
#   --fix-logrotate <file> switch a logrotate file to copytruncate (tests)

VPN_SUBNET="${VPN_SUBNET:-10.0.0.0/24}"
FAIL2BAN_IGNOREIP="${FAIL2BAN_IGNOREIP:-}"
JAIL_FILE="/etc/fail2ban/jail.d/infra-vps.local"
FILTER_DIR="/etc/fail2ban/filter.d"
LOGROTATE_FILE="/etc/logrotate.d/infra-vps-nginx"
# Ubuntu's own rotation of /var/log/fail2ban.log (package conffile).
FAIL2BAN_LOGROTATE_FILE="/etc/logrotate.d/fail2ban"
# nginx (docker-compose.yml) writes a second copy of its access log here: the
# copy in `docker logs` is lost every time the container is recreated, i.e.
# on every deploy.
NGINX_LOG_DIR="/var/log/infra-vps-nginx"
NGINX_ACCESS_LOG="${NGINX_LOG_DIR}/access.log"
# Docker networks (IPv6 clients reach nginx through docker-proxy and are logged
# with the bridge gateway address; containers calling our own domains) and
# Telegram's webhook senders (core.telegram.org/bots/webhooks).
DOCKER_SUBNETS="172.16.0.0/12"
TELEGRAM_SUBNETS="149.154.160.0/20 91.108.4.0/22"

detect_server_ips() {
  local dev
  dev="$(ip route show default 2>/dev/null | awk '{print $5; exit}')"
  [[ -n "${dev}" ]] || return 0
  ip -o addr show dev "${dev}" scope global 2>/dev/null | awk '{print $4}' | paste -sd' ' -
}
if [[ -z "${SERVER_IPS+x}" ]]; then
  SERVER_IPS="$(detect_server_ips)"
fi

ignore_list() {
  local list="127.0.0.1/8 ::1 ${VPN_SUBNET} ${DOCKER_SUBNETS}"
  if [[ -n "${SERVER_IPS}" ]]; then list+=" ${SERVER_IPS}"; fi
  list+=" ${TELEGRAM_SUBNETS}"
  if [[ -n "${FAIL2BAN_IGNOREIP}" ]]; then list+=" ${FAIL2BAN_IGNOREIP}"; fi
  printf '%s' "${list}"
}

jail_config() {
  cat <<EOF
# Managed by infra-vps/scripts/010-setup-fail2ban.sh — re-run it instead of editing.
[DEFAULT]
banaction = nftables
banaction_allports = nftables[type=allports]
ignoreip = $(ignore_list)
findtime = 10m
maxretry = 5
bantime = 1h
# Every repeat ban of the same IP doubles the time, up to a week.
bantime.increment = true
bantime.maxtime = 1w

[sshd]
enabled = true
port = ssh
backend = systemd
journalmatch = _SYSTEMD_UNIT=ssh.service + _COMM=sshd + _COMM=sshd-session

# nginx runs in Docker: published ports are DNAT-ed and forwarded, so INPUT
# never sees these packets; bans go into DOCKER-USER (iptables-nft, the same
# backend Docker uses). The port is matched after DNAT, i.e. the container
# port (nginx listens on 80/443 inside too). Only packets *to* 80/443 match,
# so replies to the containers' own outgoing connections still pass.
# `chain` must be a jail option: jail.conf's action_ passes
# chain="%(chain)s" (default INPUT), which overrides banaction's own argument.
[nginx-scan]
enabled = true
backend = polling
logpath = ${NGINX_ACCESS_LOG}
filter = infra-vps-nginx-scan
banaction = iptables[type=multiport]
chain = DOCKER-USER
port = 80,443
protocol = tcp
maxretry = 3
findtime = 1h
bantime = 1d

[nginx-4xx]
enabled = true
backend = polling
logpath = ${NGINX_ACCESS_LOG}
filter = infra-vps-nginx-4xx
banaction = iptables[type=multiport]
chain = DOCKER-USER
port = 80,443
protocol = tcp
maxretry = 100
findtime = 10m
bantime = 1h
EOF
}

# Lines are nginx's `main` format (nginx/nginx.conf):
#   1.2.3.4 - - [10/Dec/2026:22:21:41 +0000] "GET /.env HTTP/1.1" 404 146 "-" ...
# nginx escapes `"` inside fields as \x22, so [^"]* never leaves a field.
filter_config() {
  case "$1" in
    nginx-scan)
      cat <<'EOF'
# Managed by infra-vps/scripts/010-setup-fail2ban.sh — re-run it instead of editing.
# Requests for paths only vulnerability scanners ask for (none of our services
# runs PHP or serves dotfiles), answered with a 4xx.
[Definition]
scanpaths = \.env|\.git/|\.aws/|\.ssh/|\.DS_Store|\.htaccess|\.htpasswd|\.vscode/|wp-admin|wp-content|wp-includes|phpmyadmin|boaform|cgi-bin/|HNAP1|vendor/phpunit|actuator|server-status|_ignition|[^" ?]*\.php
failregex = ^<HOST> -[^"]*"[A-Z]+ /(?:[^" ?]*/)?(?:%(scanpaths)s)[^"]*" 4\d\d\s
ignoreregex =
EOF
      ;;
    nginx-4xx)
      cat <<'EOF'
# Managed by infra-vps/scripts/010-setup-fail2ban.sh — re-run it instead of editing.
# Mass client errors (path brute force, garbage on the TLS port). 401 and 429
# are left out (expired sessions, rate limits of real users); so are ACME
# challenges, the files browsers and crawlers ask for on their own, and the
# Matrix client API (busy-chat): its clients get 404 for "not set yet" in normal
# work, and Synapse limits password guessing itself.
[Definition]
failregex = ^<HOST> -[^"]*"[^"]*" (?:400|403|404|405|444)\s
ignoreregex = ^\S+ -[^"]*"[A-Z]+ /(?:\.well-known/acme-challenge/|favicon\.ico|apple-touch-icon[^" ]*|robots\.txt|_matrix/client/)
EOF
      ;;
    *)
      echo "unknown filter: $1" >&2
      return 1
      ;;
  esac
}

logrotate_config() {
  cat <<EOF
# Managed by infra-vps/scripts/010-setup-fail2ban.sh — re-run it instead of editing.
# copytruncate: nginx in the container keeps the file open.
${NGINX_ACCESS_LOG} {
    daily
    rotate 14
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
}
EOF
}

# The server agent (IavnFGV/ops-agent) mounts /var/log/fail2ban.log as a
# single file, read-only. A bind mount pins the inode: with the package's
# `create` the container would keep reading the rotated file forever. Rotate
# it in place instead (`copytruncate`; fail2ban's flushlogs still runs).
# Edits only active `create` lines, idempotent; prints "changed" on change.
logrotate_copytruncate() {
  local file="$1"
  [[ -f "${file}" ]] || return 0
  grep -qE '^[[:space:]]*copytruncate([[:space:]]|$)' "${file}" && return 0
  sed -i -E '/^[[:space:]]*create([[:space:]]|$)/d' "${file}"
  sed -i -E '0,/\{[[:space:]]*$/s//{\n    copytruncate/' "${file}"
  echo changed
}

case "${1:-}" in
  --fix-logrotate)
    logrotate_copytruncate "${2:?logrotate file}"
    exit 0
    ;;
  --print-config)
    jail_config
    exit 0
    ;;
  --print-filter)
    filter_config "${2:?filter name}"
    exit 0
    ;;
esac

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run as root: sudo bash $0"
  exit 1
fi

if ! dpkg-query -W -f='${Status}' fail2ban 2>/dev/null | grep -q "install ok installed"; then
  echo "[fail2ban] installing"
  # Wait for unattended-upgrades instead of failing on the dpkg lock.
  apt-get -o DPkg::Lock::Timeout=300 update -qq
  DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -y -qq fail2ban python3-systemd
fi

# write_managed <file> <content>: prints "changed" when the file was rewritten.
write_managed() {
  if [[ "$(cat "$1" 2>/dev/null || true)" != "$2" ]]; then
    install -d -m 0755 "$(dirname "$1")"
    printf '%s\n' "$2" > "$1"
    echo changed
  fi
}

# The nginx jails refuse to start without their log file; nginx creates it on
# its next start, but fail2ban may come first (new server).
install -d -m 0755 "${NGINX_LOG_DIR}"
[[ -e "${NGINX_ACCESS_LOG}" ]] || install -m 0644 /dev/null "${NGINX_ACCESS_LOG}"
write_managed "${LOGROTATE_FILE}" "$(logrotate_config)" >/dev/null
logrotate_copytruncate "${FAIL2BAN_LOGROTATE_FILE}" >/dev/null

changed=""
changed+="$(write_managed "${FILTER_DIR}/infra-vps-nginx-scan.conf" "$(filter_config nginx-scan)")"
changed+="$(write_managed "${FILTER_DIR}/infra-vps-nginx-4xx.conf" "$(filter_config nginx-4xx)")"
changed+="$(write_managed "${JAIL_FILE}" "$(jail_config)")"

# Refuse a broken config before touching the running service.
fail2ban-client -t >/dev/null

systemctl enable fail2ban >/dev/null 2>&1
if [[ -n "${changed}" ]] || ! systemctl is-active --quiet fail2ban; then
  systemctl restart fail2ban
  echo "[fail2ban] (re)started"
fi

# The socket appears a moment after start.
for _ in $(seq 1 20); do
  fail2ban-client ping >/dev/null 2>&1 && break
  sleep 0.5
done
for jail in sshd nginx-scan nginx-4xx; do
  fail2ban-client status "${jail}" | sed 's/^/[fail2ban] /'
done
