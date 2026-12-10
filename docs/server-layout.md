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

## Notes

- Keep application data out of the git repo.
- Keep WireGuard state on the host only.
- Keep `edge` as the single shared Docker network for published services.
- `egress-<profile>` (internal, one per profile = service of
  `config/egress.yml`, created by the infra deploy) are for isolated workers;
  their only way out is their profile's proxy (`docs/egress-proxy.md`).
- Keep Google Drive sync as a local-folder push workflow, not a live mount.
- Every service may place secret static files under
  `/srv/service-static/<service-name>/`.

Example:

```text
/opt/dockge/stacks/hello-test
/srv/services/hello-test
/srv/service-static/hello-test
```
