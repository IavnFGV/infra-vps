#!/usr/bin/env bash
set -euo pipefail

ENV_FILE="${ENV_FILE:-/etc/drive-sync.env}"

if [[ -f "${ENV_FILE}" ]]; then
  # shellcheck disable=SC1090
  source "${ENV_FILE}"
fi

SYNC_NAME="${SYNC_NAME:-drive-sync-push}"
LOCAL_SYNC_ROOT="${LOCAL_SYNC_ROOT:-/srv/drive-sync}"
DRIVE_REMOTE="${DRIVE_REMOTE:-}"
DRIVE_PATH="${DRIVE_PATH:-}"
RCLONE_BIN="${RCLONE_BIN:-$(command -v rclone || true)}"
RCLONE_FLAGS="${RCLONE_FLAGS:---fast-list --create-empty-src-dirs --transfers 4 --checkers 8}"

timestamp() {
  date -u +"%Y-%m-%dT%H:%M:%SZ"
}

log() {
  printf '%s [%s] %s\n' "$(timestamp)" "${SYNC_NAME}" "$*"
}

fail() {
  log "ERROR: $*" >&2
  exit 1
}

require_var() {
  local name="$1"
  if [[ -z "${!name:-}" ]]; then
    fail "Missing required setting: ${name}"
  fi
}

require_var "DRIVE_REMOTE"
require_var "DRIVE_PATH"

if [[ -z "${RCLONE_BIN}" ]]; then
  fail "rclone not found in PATH"
fi

if [[ ! -d "${LOCAL_SYNC_ROOT}" ]]; then
  fail "Local sync root does not exist: ${LOCAL_SYNC_ROOT}"
fi

REMOTE_TARGET="${DRIVE_REMOTE}:${DRIVE_PATH}"
LOCK_FILE="${LOCK_FILE:-/run/lock/drive-sync-push.lock}"
MACHINE_ID_FILE="${MACHINE_ID_FILE:-/etc/machine-id}"
MARKER=".drive-sync-owner"
MODE="${1:-push}"

case "${MODE}" in
  push|--claim|--restore) ;;
  *) fail "Unknown argument: ${MODE} (nothing, --restore or --claim)" ;;
esac

# Cron starts a push every 5 minutes; a large upload takes longer.
exec 9>"${LOCK_FILE}"
if ! flock -n 9; then
  [[ "${MODE}" == push ]] || fail "Another sync is running, try again later"
  log "Previous sync is still running, skipping"
  exit 0
fi

node_id() { sha256sum "${MACHINE_ID_FILE}" | cut -c1-16; }

# `rclone sync` makes the remote equal to the local folder, so a new server with
# an empty folder would delete every backup. The remote therefore names the one
# server that may push; another one has to restore first and then claim it.
missing_locally() {
  local dirs dir
  dirs="$("${RCLONE_BIN}" lsf -R --dirs-only "${REMOTE_TARGET}")" || fail "Cannot list ${REMOTE_TARGET}"
  while IFS= read -r dir; do
    [[ -z "${dir}" || -d "${LOCAL_SYNC_ROOT}/${dir}" ]] || printf '%s\n' "${dir}"
  done <<< "${dirs}"
}

claim() {
  local missing
  missing="$(missing_locally)"
  if [[ -n "${missing}" ]]; then
    log "Folders on the remote that are missing here:"
    printf '%s\n' "${missing}" | head -n 20
    fail "Refusing to push: it would delete them. Run: drive-sync-push --restore, then --claim"
  fi
  node_id > "${LOCAL_SYNC_ROOT}/${MARKER}"
  "${RCLONE_BIN}" copyto "${LOCAL_SYNC_ROOT}/${MARKER}" "${REMOTE_TARGET}/${MARKER}"
  log "This server now owns ${REMOTE_TARGET}"
}

check_owner() {
  local files owner
  files="$("${RCLONE_BIN}" lsf --files-only "${REMOTE_TARGET}")" || fail "Cannot list ${REMOTE_TARGET}"
  if ! grep -Fxq "${MARKER}" <<< "${files}"; then
    claim   # first run with this check, or an empty remote
    return
  fi
  owner="$("${RCLONE_BIN}" cat "${REMOTE_TARGET}/${MARKER}")" || fail "Cannot read ${MARKER}"
  if [[ "${owner}" != "$(node_id)" ]]; then
    fail "${REMOTE_TARGET} belongs to another server. Moving here? Run: drive-sync-push --restore, then --claim"
  fi
  node_id > "${LOCAL_SYNC_ROOT}/${MARKER}"
}

log "Starting push sync"
log "Local root: ${LOCAL_SYNC_ROOT}"
log "Remote: ${REMOTE_TARGET}"

if ! "${RCLONE_BIN}" listremotes | grep -Fxq "${DRIVE_REMOTE}:"; then
  fail "Configured remote '${DRIVE_REMOTE}' is not present in rclone config"
fi

log "Checking remote connectivity"
"${RCLONE_BIN}" about "${DRIVE_REMOTE}:" >/dev/null

log "Ensuring remote path exists"
"${RCLONE_BIN}" mkdir "${REMOTE_TARGET}"

if [[ "${MODE}" == --restore ]]; then
  log "Copying ${REMOTE_TARGET} to ${LOCAL_SYNC_ROOT} (nothing is deleted)"
  "${RCLONE_BIN}" copy "${REMOTE_TARGET}" "${LOCAL_SYNC_ROOT}" --create-empty-src-dirs --transfers 4 --checkers 8
  log "Restore completed. Next: restore the services, then drive-sync-push --claim"
  exit 0
fi
if [[ "${MODE}" == --claim ]]; then claim; else check_owner; fi

log "Running rclone sync"
"${RCLONE_BIN}" sync "${LOCAL_SYNC_ROOT}" "${REMOTE_TARGET}" ${RCLONE_FLAGS} --progress

log "Push sync completed successfully"
