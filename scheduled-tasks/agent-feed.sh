#!/usr/bin/env bash
set -euo pipefail

# Host-side feed for the ops-agent (infra-vps#11): host facts the agent's
# container cannot see and GitHub events of the service repos, as JSON in
# /var/lib/infra-vps/agent-feed (mounted read-only into the agent as
# /host/agent-feed). The GitHub token never leaves the host. docs/ops-agent.md.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
export AGENT_FEED_DIR="${AGENT_FEED_DIR:-/var/lib/infra-vps/agent-feed}"
export INFRA_MASTER_KEY_FILE="${INFRA_MASTER_KEY_FILE:-/opt/infra-secrets/master.key}"

install -d -m 0755 "${AGENT_FEED_DIR}"
printf '%s [agent-feed] ' "$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
python3 -I "${REPO_ROOT}/scripts/agent-feed.py" all | tr '\n' ' '
echo
