# fail2ban (SSH)

Bans IPs that fail SSH logins. SSH is key-only, so these are not real break-in
attempts, but without bans they are thousands of journal lines a day that hide
anything real (the journal of this server had ~320k matching lines).

`scripts/010-setup-fail2ban.sh` installs and configures it. It is part of the
bootstrap sequence and every infra deploy runs it, so a new server gets it
without extra steps. Config: `/etc/fail2ban/jail.d/infra-vps.local` (managed,
re-run the script instead of editing).

| Setting | Value |
|---------|-------|
| Jail | `sshd`, journal backend (`ssh.service`, `sshd` + `sshd-session`) |
| Rule | 5 failures in 10 min |
| Ban | 1 h, doubled on every repeat ban of the same IP, max 1 week |
| Firewall | nftables (its own table, independent of Docker's rules) |
| Never banned | localhost, WireGuard subnet (`VPN_SUBNET`, default `10.0.0.0/24`), `FAIL2BAN_IGNOREIP` |

Only SSH: nginx runs in Docker, and banning HTTP clients needs rules in the
`DOCKER-USER` chain (not done yet).

## Commands

```bash
sudo fail2ban-client status sshd             # current and total bans
sudo fail2ban-client set sshd unbanip <ip>   # if you banned yourself
sudo FAIL2BAN_IGNOREIP="<ip>" bash scripts/010-setup-fail2ban.sh
```

If you get banned: connect over WireGuard (never banned), or wait for the ban to
expire. GitHub Actions deploys log in with a key and never fail, so they are not
banned.

## History

The original `harden-server.sh` (SSH hardening + fail2ban) was deleted on
2026-05-31 in "Refocus repo as VPS control plane". Its SSH part moved into
`001-setup-server.sh`; fail2ban was dropped, so the current server never had it.
