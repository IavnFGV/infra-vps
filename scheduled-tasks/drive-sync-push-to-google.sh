#!/usr/bin/env bash
set -euo pipefail

# Keep the installed helper equal to the repo: deploys update only the repo.
SOURCE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/scripts/drive-sync-push.sh"
HELPER=/usr/local/bin/drive-sync-push
cmp -s "${SOURCE}" "${HELPER}" || install -m 0755 "${SOURCE}" "${HELPER}"

exec "${HELPER}"
