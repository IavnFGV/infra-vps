#!/usr/bin/env bash
set -euo pipefail

# Keep cloud-init's network hotplug away from Docker's veth interfaces.
# Idempotent; part of the bootstrap sequence and run by every infra deploy.
# Details: docs/cloud-init-hotplug.md (ops-agent#2).
#
# On Hetzner cloud-init installs a udev rule that calls its hotplug hook for
# every new interface with a MAC starting with 86. Docker's veth MACs are
# random, some start with 86 too; they are not in the provider's metadata and
# cloud-init-hotplugd.service fails. cloud-init owns that file and may write it
# again, so it is only read here. Our own file sorts after it and replaces the
# queued command for such veth interfaces. Real network cards never match.
#
# Does nothing (exit 0) when cloud-init's file is absent or its rule is not the
# one known here.
#
# Options (environment):
#   UDEV_RULES_DIR   default /etc/udev/rules.d; another folder needs no root (tests)
#   --print-rule     print our rules file and exit

DEFAULT_RULES_DIR="/etc/udev/rules.d"
RULES_DIR="${UDEV_RULES_DIR:-${DEFAULT_RULES_DIR}}"
CLOUD_INIT_FILE="${RULES_DIR}/90-cloud-init-hook-hotplug.rules"
# udev reads the files in name order: this one must stay after cloud-init's.
OUR_FILE="${RULES_DIR}/91-infra-vps-cloud-init-veth.rules"

log() { echo "[cloud-init-hotplug] $*"; }

# `RUN=` resets the list of queued commands. It cannot be empty: udev rejects
# RUN="" as invalid, hence `true`. Rules after this file (99-systemd: sysctl
# for the new interface) still add theirs.
rule_config() {
  cat <<'EOF'
# Managed by infra-vps/scripts/011-setup-cloud-init-hotplug.sh — re-run it instead of editing.
# Docker's veth interfaces are not the provider's network cards: drop the
# hotplug hook that 90-cloud-init-hook-hotplug.rules has queued for them.
ACTION=="add", SUBSYSTEM=="net", KERNEL=="veth*", ATTR{address}=="86:*", RUN="/usr/bin/true"
EOF
}

# The rule as cloud-init writes it, or with the exception added by hand on 2026-12-18.
known_cloud_init_rule() {
  grep -qE '^SUBSYSTEM=="net",( *KERNEL!="veth\*",)? *ATTR\{address\}=="86:\*", *GOTO="cloudinit_hook" *$' "$1" \
    && grep -qE '^SUBSYSTEM=="net", *RUN\+="[^" ]*/hook-hotplug" *$' "$1"
}

if [[ "${1:-}" == "--print-rule" ]]; then
  rule_config
  exit 0
fi

if [[ "${EUID}" -ne 0 && "${RULES_DIR}" == "${DEFAULT_RULES_DIR}" ]]; then
  echo "Run as root: sudo bash $0"
  exit 1
fi

if [[ ! -f "${CLOUD_INIT_FILE}" ]]; then
  log "${CLOUD_INIT_FILE} not found: nothing to do"
  exit 0
fi
if ! known_cloud_init_rule "${CLOUD_INIT_FILE}"; then
  log "WARNING: the rule in ${CLOUD_INIT_FILE} is not the known one, nothing changed; see docs/cloud-init-hotplug.md"
  exit 0
fi

if [[ -f "${OUR_FILE}" && "$(cat "${OUR_FILE}")" == "$(rule_config)" ]]; then
  log "veth exception is in place"
  exit 0
fi

# Refuse a broken rule before touching the live folder (`udevadm verify`: systemd >= 254).
tmp_dir="$(mktemp -d)"
trap 'rm -rf "${tmp_dir}"' EXIT
new_file="${tmp_dir}/$(basename "${OUR_FILE}")"
rule_config > "${new_file}"
udev_version="$(udevadm --version)"
if (( ${udev_version%%[!0-9]*} >= 254 )); then
  if ! verify_output="$(udevadm verify "${new_file}" 2>&1)"; then
    printf '%s\n' "${verify_output}" >&2
    log "ERROR: udev rejects the rule, nothing changed" >&2
    exit 1
  fi
fi

had_old=""
if [[ -f "${OUR_FILE}" ]]; then
  cp -p "${OUR_FILE}" "${tmp_dir}/old"
  had_old=1
fi
install -m 0644 "${new_file}" "${OUR_FILE}"
# Only rereads the files: no events are replayed, existing interfaces stay as they are.
if ! udevadm control --reload; then
  if [[ -n "${had_old}" ]]; then cp -p "${tmp_dir}/old" "${OUR_FILE}"; else rm -f "${OUR_FILE}"; fi
  log "ERROR: udevadm control --reload failed, ${OUR_FILE} put back as it was" >&2
  exit 1
fi
log "veth exception installed: ${OUR_FILE}"
