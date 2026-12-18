#!/usr/bin/env bash
set -euo pipefail

# Telegram auto-fix buttons of the security report (scripts/security-fix-bot.py)
# as a systemd service. Idempotent; the infra deploy runs it every time.
#
# The bot is restarted only when its code or unit changed: a fix of infra-vps
# itself runs this deploy, and must not kill the bot that waits for it.
#
# It also prepares the folders of the agent's root requests (infra-vps#8,
# docs/agent-requests.md); whether the bot answers them is AGENT_REQUESTS in
# the notify config (default off):
#   /var/lib/infra-vps/agent-requests/inbox    1 MiB tmpfs, uid/gid 10001 (the
#       ops-agent writes requests; mounted read-write into it). The directory
#       under the mount is root 0700, so without the tmpfs nothing can be written.
#   /var/lib/infra-vps/agent-requests/results  root:10001 0750 (read-only in the agent)
#   /var/lib/infra-vps/agent-executor          root 0700 (pending approvals; never mounted)
#   /etc/infra-vps/agent-allow.json            root 0600 (rules; written by the bot)
#
# And for infra-vps#11 (docs/ops-agent.md):
#   /var/lib/infra-vps/agent-feed   root 0755, read-only in the agent as
#       /host/agent-feed: host facts + GitHub events (scheduled-tasks/agent-feed.sh)
#       and, with SECURITY_REPORT_TO_AGENT=on, the daily security report hand-off
#   /usr/local/sbin/infra-vps-security-fix -> scripts/security-fix-bot.py: the
#       command a report fix runs as an agent request (`infra-vps-security-fix run <id>`)
#
# Options (environment):
#   ENABLE_FIX_BOT=true   false = stop and disable the service

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run as root: sudo bash $0"
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
UNIT_NAME="infra-vps-security-fix-bot.service"
UNIT_FILE="/etc/systemd/system/${UNIT_NAME}"
STAMP_FILE="/var/lib/infra-vps/security-fix-bot.sha256"
ENABLE_FIX_BOT="${ENABLE_FIX_BOT:-true}"
AGENT_UID=10001
REQUESTS_DIR="/var/lib/infra-vps/agent-requests"
INBOX="${REQUESTS_DIR}/inbox"

if [[ "${ENABLE_FIX_BOT}" != "true" ]]; then
  systemctl disable --now "${UNIT_NAME}" 2>/dev/null || true
  echo "[fix-bot] disabled"
  exit 0
fi

unit="$(cat <<UNIT
# Managed by infra-vps/scripts/009-setup-security-fix-bot.sh — re-run it instead of editing.
[Unit]
Description=infra-vps security report auto-fix buttons (Telegram)
After=network-online.target docker.service
Wants=network-online.target

[Service]
Environment=INFRA_MASTER_KEY_FILE=/opt/infra-secrets/master.key
ExecStart=/usr/bin/python3 -I ${REPO_ROOT}/scripts/security-fix-bot.py
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
UNIT
)"

install -d -m 0755 "$(dirname "${STAMP_FILE}")"

# ---- agent request folders ----------------------------------------------------
install -d -m 0755 -o root -g root "${REQUESTS_DIR}" /etc/infra-vps
install -d -m 0750 -o root -g "${AGENT_UID}" "${REQUESTS_DIR}/results"
install -d -m 0700 -o root -g root /var/lib/infra-vps/agent-executor
install -d -m 0755 -o root -g root /var/lib/infra-vps/agent-feed
ln -sfn "${REPO_ROOT}/scripts/security-fix-bot.py" /usr/local/sbin/infra-vps-security-fix
mount_unit="$(systemd-escape -p --suffix=mount "${INBOX}")"
mount_file="/etc/systemd/system/${mount_unit}"
mount_text="$(cat <<UNIT
# Managed by infra-vps/scripts/009-setup-security-fix-bot.sh — re-run it instead of editing.
# The ops-agent's request inbox: small (a full inbox cannot fill the disk),
# its own filesystem (no hard links to host files), noexec.
[Unit]
Description=infra-vps agent request inbox (tmpfs, writable by uid ${AGENT_UID})
Before=docker.service

[Mount]
What=tmpfs
Where=${INBOX}
Type=tmpfs
Options=size=1m,nr_inodes=256,mode=0700,uid=${AGENT_UID},gid=${AGENT_UID},nosuid,nodev,noexec

[Install]
WantedBy=multi-user.target
UNIT
)"
if ! mountpoint -q "${INBOX}"; then
  install -d -m 0700 -o root -g root "${INBOX}"
fi
if [[ "$(cat "${mount_file}" 2>/dev/null || true)" != "${mount_text}" ]]; then
  if mountpoint -q "${INBOX}"; then
    # Remounting would leave a running ops-agent on the old tmpfs.
    echo "[fix-bot] WARNING: ${mount_unit} changed; applies after reboot (or restart the mount, then the ops-agent stack)"
  fi
  printf '%s\n' "${mount_text}" > "${mount_file}"
  systemctl daemon-reload
fi
systemctl enable "${mount_unit}" >/dev/null 2>&1
mountpoint -q "${INBOX}" || systemctl start "${mount_unit}"
echo "[fix-bot] agent request inbox: $(findmnt -no FSTYPE,OPTIONS "${INBOX}")"
if [[ "$(cat "${UNIT_FILE}" 2>/dev/null || true)" != "${unit}" ]]; then
  printf '%s\n' "${unit}" > "${UNIT_FILE}"
  systemctl daemon-reload
fi

stamp="$(cat "${UNIT_FILE}" "${REPO_ROOT}/scripts/security-fix-bot.py" "${REPO_ROOT}/scripts/agent_executor.py" "${REPO_ROOT}/scripts/github_read.py" | sha256sum | cut -d' ' -f1)"
systemctl enable "${UNIT_NAME}" >/dev/null 2>&1
if [[ "$(cat "${STAMP_FILE}" 2>/dev/null || true)" != "${stamp}" ]] || ! systemctl is-active --quiet "${UNIT_NAME}"; then
  systemctl restart "${UNIT_NAME}"
  printf '%s\n' "${stamp}" > "${STAMP_FILE}"
  echo "[fix-bot] (re)started ${UNIT_NAME}"
else
  echo "[fix-bot] ${UNIT_NAME} is up to date"
fi
