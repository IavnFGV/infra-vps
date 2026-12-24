# fail2ban (SSH and nginx)

Bans IPs that fail SSH logins, and HTTP clients that scan nginx. SSH is
key-only, so failed logins are not real break-in attempts, but without bans
they are thousands of journal lines a day that hide anything real (the journal
of this server had ~320k matching lines).

`scripts/010-setup-fail2ban.sh` installs and configures it. It is part of the
bootstrap sequence and every infra deploy runs it, so a new server gets it
without extra steps. Managed files (re-run the script instead of editing):
`/etc/fail2ban/jail.d/infra-vps.local`,
`/etc/fail2ban/filter.d/infra-vps-nginx-{scan,4xx}.conf`,
`/etc/logrotate.d/infra-vps-nginx`. It also switches Ubuntu's
`/etc/logrotate.d/fail2ban` from `create` to `copytruncate`: the server agent
(IavnFGV/ops-agent) bind-mounts `/var/log/fail2ban.log` as a single file,
and a file bind mount pins the inode (after a `create` rotation the container
would keep reading the old file).

## Jails

| Jail | Reads | Rule | Ban | Firewall |
|------|-------|------|-----|----------|
| `sshd` | journal (`ssh.service`, `sshd` + `sshd-session`) | 5 failures in 10 min | 1 h | nftables (own table `f2b-table`) |
| `nginx-scan` | `/var/log/infra-vps-nginx/access.log` | 3 scanner-path requests answered 4xx in 1 h | 1 day | iptables, chain `DOCKER-USER`, tcp 80,443 |
| `nginx-4xx` | same | 100 responses 400/403/404/405/444 in 10 min | 1 h | same |

Every repeat ban of the same IP doubles the time, up to a week (all jails).

Never banned (`ignoreip`, all jails): localhost, WireGuard subnet
(`VPN_SUBNET`, default `10.0.0.0/24`), Docker networks `172.16.0.0/12`, the
server's own addresses (`SERVER_IPS`, default: global addresses of the
default-route interface), Telegram's webhook senders `149.154.160.0/20` and
`91.108.4.0/22`, and `FAIL2BAN_IGNOREIP`.

### nginx details

- **Log.** nginx writes a second copy of its access log (`main` format, real
  client IP in `$remote_addr`) to `/var/log/infra-vps-nginx/access.log`
  (bind mount in `docker-compose.yml`, line in `nginx/nginx.conf`). The copy in
  `docker logs` is lost every time the container is recreated, which is every
  deploy (the image is rebuilt with a fresh `SECURITY_REFRESH`). Rotated daily,
  14 days kept, `copytruncate` (nginx keeps the file open).
- **Why DOCKER-USER.** Published ports are DNAT-ed to the container and the
  packets are *forwarded*: rules in INPUT (and fail2ban's default nftables
  table, which hooks input) never see them. Docker's firewall here is
  iptables-nft (`iptables -V` → `nf_tables`), and Docker jumps from FORWARD to
  `DOCKER-USER` first, so the jails use fail2ban's `iptables` action and the
  jail option `chain = DOCKER-USER`. Trap: `iptables[chain=DOCKER-USER]` as a
  banaction argument is silently ignored (jail.conf's `action_` passes
  `chain="%(chain)s"`, default `INPUT`); the first deploy put the jump into
  INPUT that way. On the first ban fail2ban creates chain
  `f2b-nginx-scan` (or `f2b-nginx-4xx`) and inserts
  `-p tcp -m multiport --dports 80,443 -j f2b-...` into `DOCKER-USER`.
  The port is matched after DNAT, i.e. the container port (nginx listens on
  80/443 inside too). Only packets *to* 80/443 match, so replies to the
  containers' own outgoing HTTPS connections are never dropped.
- **Scanner paths** (`nginx-scan`): `.env`, `.git/`, `.aws/`, `.ssh/`,
  `.DS_Store`, `.htaccess`, `.htpasswd`, `.vscode/`, `wp-admin`, `wp-content`,
  `wp-includes`, `phpmyadmin`, `boaform`, `cgi-bin/`, `HNAP1`,
  `vendor/phpunit`, `actuator`, `server-status`, `_ignition`, and any `*.php`
  — at any depth of the path, not in the query string. None of our services
  runs PHP or serves dotfiles; a service that really answers such a path with
  2xx/3xx is not counted (only 4xx are).
- **Mass 4xx** (`nginx-4xx`): 401 and 429 are not counted (expired sessions,
  rate limits of real users); neither are `/.well-known/acme-challenge/`
  (certificate renewals: Let's Encrypt validates from changing IPs),
  `favicon.ico`, `apple-touch-icon*`, `robots.txt`; nor `/_matrix/client/`
  (busy-chat: a 404 there means "not set yet", Synapse rate-limits logins).
- **IPv6.** Docker has no IPv6 on this server, so IPv6 clients reach nginx
  through `docker-proxy` and are logged with the bridge gateway address
  (172.x, never banned). Only IPv4 clients can be banned.
- **Boot / Docker restarts.** fail2ban's iptables action creates its chain on
  the first ban, not at start, so starting before Docker is fine. fail2ban
  restarts re-add active bans from its database.

## Commands

```bash
sudo fail2ban-client status                       # jails
sudo fail2ban-client status nginx-scan            # current and total bans
sudo fail2ban-client set nginx-scan unbanip <ip>  # unban (same for sshd, nginx-4xx)
sudo iptables -S DOCKER-USER; sudo iptables -S f2b-nginx-scan
sudo FAIL2BAN_IGNOREIP="<ip>" bash scripts/010-setup-fail2ban.sh
# Test a filter against the log:
sudo fail2ban-regex /var/log/infra-vps-nginx/access.log /etc/fail2ban/filter.d/infra-vps-nginx-scan.conf
```

If you get banned: connect over WireGuard (never banned), or wait for the ban to
expire. GitHub Actions deploys log in with a key and never fail, so they are not
banned by `sshd`; they do not use HTTP.

## History

The original `harden-server.sh` (SSH hardening + fail2ban) was deleted on
2026-05-31 in "Refocus repo as VPS control plane". Its SSH part moved into
`001-setup-server.sh`; fail2ban was dropped, so the server never had it until
2026-12-10 (SSH). nginx jails added 2026-12-11 (issue #12).
