# Server layout

Suggested layout on the VPS:

```text
/opt/infra-vps
/opt/dockge
/opt/dockge/stacks
/srv/services
/srv/service-static
/srv/scheduled-tasks.d
/srv/drive-sync
/opt/infra-secrets
/etc/wireguard
/var/log/infra-vps-nginx
```

## Ownership

- `/opt/infra-vps` - this repo
- `/opt/dockge` - Dockge install and compose file, owned by `deploy`
- `/opt/dockge/data` - Dockge application data, owned by `deploy`
- `/opt/dockge/stacks/<stack>` - compose stacks managed by Dockge, owned by `deploy`
- `/srv/services/<service>` - persistent application data, owned by `deploy`
- `/srv/service-static/<service>` - secret static files for the service, owned by `deploy`
- `/srv/scheduled-tasks.d/<service>` - symlinked scheduled tasks published by services, owned by `deploy`
- `/srv/drive-sync/...` - push-only sync root for Google Drive exports and convenience copies
- `/opt/infra-secrets/master.key` - registry encryption key
- `/etc/wireguard` - host WireGuard state
- `/var/log/infra-vps-nginx/access.log` - copy of the nginx access log that survives
  container recreation (14 days, logrotate); read by fail2ban (`docs/fail2ban.md`)

## Stacks without ingress

- `/opt/dockge/stacks/ops-agent` - the server agent (private repo
  IavnFGV/ops-agent, deployed by its own CI; the server reads the repo with
  the read-only deploy key `~deploy/.ssh/ops-agent-deploy`). No domain, no
  `edge`, so it is not in the service registry. Only network
  `egress-ops-agent`; host sources read-only: `/var/log/journal`,
  `/run/log/journal`, `/var/log/infra-vps-nginx`, `/var/log/infra-vps-security`,
  `/var/log/fail2ban.log` (as `/host/<path>` inside); request results
  read-only and the request inbox read-write (`/host/agent-requests/...`,
  the agent's only writable host mount). Named volumes `ops-agent_state`
  (SQLite, Codex login at `/state/codex`), `ops-agent_relay` (text files
  agent <-> relay), `ops-agent_relay-state`. Second container `relay`
  (Telegram relay, bot token) only on `egress-ops-agent-relay`.

## Agent requests (docs/agent-requests.md)

- `/var/lib/infra-vps/agent-requests/inbox` - 1 MiB tmpfs owned by uid 10001
  (ops-agent writes requests; systemd mount unit from `009-setup-security-fix-bot.sh`)
- `/var/lib/infra-vps/agent-requests/results` - `root:10001` 0750, results (read-only in the agent)
- `/var/lib/infra-vps/agent-executor/state.json` - root only: pending approvals
- `/etc/infra-vps/agent-allow.json` - root 0600: allow rules ("Always" presses)
- `/var/lib/infra-vps/agent-feed/` - root 0755, read-only in the agent as
  `/host/agent-feed`: `host.json`, `github.json` (task `agent-feed`, every 15 min),
  `security-report.json` (only with `SECURITY_REPORT_TO_AGENT=on`); docs/ops-agent.md
- `/usr/local/sbin/infra-vps-security-fix` - link to `scripts/security-fix-bot.py`
  (`run <id>` = a report fix as an agent request)

## Notes

- Keep application data out of the git repo.
- Keep WireGuard state on the host only.
- Keep `edge` as the single shared Docker network for published services.
- `egress-<profile>` (internal, one per profile = service of
  `config/egress.yml`, created by the infra deploy) are for isolated workers;
  their only way out is their profile's proxy (`docs/egress-proxy.md`).
  `egress-ops-agent` also has `docker-ro` (read-only Docker API for the agent,
  `tcp://docker-ro:2375`, `docs/docker-ro.md`).
- Keep Google Drive sync as a local-folder push workflow, not a live mount.
- Every service may place secret static files under
  `/srv/service-static/<service-name>/`.

Example:

```text
/opt/dockge/stacks/hello-test
/srv/services/hello-test
/srv/service-static/hello-test
```
