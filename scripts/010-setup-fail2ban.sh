#!/usr/bin/env bash
set -euo pipefail

# fail2ban for sshd on the host. Idempotent; part of the bootstrap sequence and
# run by every infra deploy, so a new server gets it without extra steps.
#
# The jail reads sshd from the journal (backend=systemd). OpenSSH >= 9.8 logs
# failed logins from the `sshd-session` process; journalmatch lists it
# explicitly (as the upstream filter does) so the jail does not depend on how
# ssh is started (ssh.service or socket activation). Our file is *.local, read
# after Ubuntu's jail.d/defaults-debian.conf.
#
# Options (environment):
#   FAIL2BAN_IGNOREIP   extra addresses/CIDRs never banned (space separated)
#   VPN_SUBNET          WireGuard subnet, never banned (default 10.0.0.0/24)
#   --print-config      print the jail file and exit (no root needed; tests)

VPN_SUBNET="${VPN_SUBNET:-10.0.0.0/24}"
FAIL2BAN_IGNOREIP="${FAIL2BAN_IGNOREIP:-}"
JAIL_FILE="/etc/fail2ban/jail.d/infra-vps.local"

jail_config() {
  cat <<EOF
# Managed by infra-vps/scripts/010-setup-fail2ban.sh — re-run it instead of editing.
[DEFAULT]
banaction = nftables
banaction_allports = nftables[type=allports]
ignoreip = 127.0.0.1/8 ::1 ${VPN_SUBNET}${FAIL2BAN_IGNOREIP:+ ${FAIL2BAN_IGNOREIP}}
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
EOF
}

if [[ "${1:-}" == "--print-config" ]]; then
  jail_config
  exit 0
fi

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

config="$(jail_config)"
changed=false
if [[ "$(cat "${JAIL_FILE}" 2>/dev/null || true)" != "${config}" ]]; then
  install -d -m 0755 "$(dirname "${JAIL_FILE}")"
  printf '%s\n' "${config}" > "${JAIL_FILE}"
  changed=true
fi

# Refuse a broken config before touching the running service.
fail2ban-client -t >/dev/null

systemctl enable fail2ban >/dev/null 2>&1
if [[ "${changed}" == true ]] || ! systemctl is-active --quiet fail2ban; then
  systemctl restart fail2ban
  echo "[fail2ban] (re)started"
fi

# The socket appears a moment after start.
for _ in $(seq 1 20); do
  fail2ban-client ping >/dev/null 2>&1 && break
  sleep 0.5
done
fail2ban-client status sshd | sed 's/^/[fail2ban] /'
