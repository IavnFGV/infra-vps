# infra-vps repository guidance

## What this is
Infrastructure of one VPS (`ssh vps1`, Ubuntu, Docker with the containerd
image store): shared nginx + certbot, service registry, scheduled tasks,
backups, host security updates, the daily security report with Telegram
auto-fix buttons, and Dockge (stack UI, localhost only).
Applications (EnglishBot-with-agents, tts-service, report-hub, the server
agent ops-agent (private), ...) live in their own
repos and deploy themselves into `/opt/dockge/stacks/<service>` via their
GitHub Actions.

## Read this first
1. `AGENTS.md` (this file)
2. `docs/codex-handoff.md` — scope and constraints (no k8s/Traefik/Ansible...)
3. `docs/server-layout.md` — paths on the server
4. `docs/security-updates.md` — updates, security report, auto-fix buttons
5. `docs/egress-proxy.md` — egress profiles (`config/egress.yml`): an internal
   network + allowlist proxy per profile for isolated (agent) containers
6. `docs/fail2ban.md` — SSH and nginx bans (`010-setup-fail2ban.sh`)
7. `docs/docker-ro.md` — read-only Docker API proxy for the server agent
8. `docs/agent-requests.md` — root requests of the server agent (rules +
   Telegram buttons), part of the security-fix bot, off by default
9. `docs/cloud-init-hotplug.md` — udev exception for Docker's veth interfaces
10. `CHANGELOG.md` — what changed and why, newest first

## Server facts that are easy to get wrong
- The repo clone on the server is `/workspaces/infra-vps` (some docs say
  `/opt/infra-vps`). Deploy = push to `main`: `.github/workflows/deploy.yml`
  runs tests, then on the server `006-deploy-infra.sh`, `apply-services.sh`,
  `007-install-dockge.sh` (if Dockge is installed), `009-setup-security-fix-bot.sh`,
  `010-setup-fail2ban.sh`, `011-setup-cloud-init-hotplug.sh`.
- Push over SSH: `git push git@github.com:IavnFGV/infra-vps.git main`.
- Secrets are committed encrypted (`enc:...`, `scripts/encrypt-value.sh`);
  the master key is `/opt/infra-secrets/master.key` on the server only.
  `decrypt-value.sh` needs `INFRA_MASTER_KEY_FILE` (it defaults to `$HOME`).
- containerd image store: a container's `.Image` is the index digest and may
  not resolve with `docker image inspect <id>`; resolve by tag (`.Config.Image`).
- Images we build (nginx, Dockge, services) must pass a per-build
  `SECURITY_REFRESH` build arg before their `apt-get/apk upgrade` layer,
  otherwise the build cache silently keeps old packages.
- The report treats an image as ours when it has the compose project label
  (compose builds) or `infra-vps.local-build` (images built with `docker build`,
  e.g. Dockge). Without either, its findings are routed to "upstream".
- systemd units run without `HOME`; scripts with `set -u` must not expand it bare.
- nginx is recreated on every deploy (fresh image), so `docker logs` holds only
  the time since the last deploy; history is in `/var/log/infra-vps-nginx/`.
  Host firewall rules for nginx clients go into `DOCKER-USER` (iptables-nft),
  not INPUT (`docs/fail2ban.md`); in fail2ban set `chain = DOCKER-USER` as a
  jail option, `iptables[chain=...]` is silently overridden to INPUT.
- `pgrep -f <name>` over `ssh` matches the ssh command line itself.
- A bind mount of a single host file pins its inode: after a logrotate
  `create` rotation the container reads the old file forever. ops-agent mounts
  `/var/log/fail2ban.log`, so `010-setup-fail2ban.sh` switches it to
  `copytruncate`. Short compose volume syntax also creates a missing source as
  a root-owned directory: use `bind: {create_host_path: false}`.
- `VPS_HOST_FINGERPRINT` for `appleboy/ssh-action` (drone-ssh) is the host's
  ECDSA key fingerprint (`ssh-keygen -lf /etc/ssh/ssh_host_ecdsa_key.pub`);
  the ED25519 one fails with "host key fingerprint mismatch".
- `/etc/infra-vps/notify.env` is an optional server-local override of
  `config/notify.env` (it may not exist yet; `tee -a` creates it). On vps1 it
  holds `AGENT_REQUESTS=on` and `SECURITY_REPORT_TO_AGENT=on` since 2026-12-11.
- Private service repos (ops-agent) are cloned on the server with a read-only
  deploy key (`~deploy/.ssh/<repo>-deploy`), not anonymously.
- `docker compose` in the repo dir on the server reads
  `COMPOSE_FILE=docker-compose.yml:docker-compose.egress.yml` from `.env`; the
  second file is generated (gitignored) from `config/egress.yml` by the deploy.
  On a fresh clone run `006-deploy-infra.sh` (or `scripts/egress-profiles.py
  compose docker-compose.egress.yml`) before any `docker compose`.
- egress-proxy: any request to tinyproxy (even a healthcheck to itself) is
  logged, and a host-less one as a deny; the healthcheck reads
  `/proc/net/tcp` instead so the decision log stays clean. Through the proxy,
  check the CONNECT code (`curl -w '%{http_connect}'`), not `%{http_code}`:
  chatgpt.com itself answers 403 (Cloudflare) to curl.
- `api.telegram.org` is allowed only in egress profiles `ops-agent-relay`
  (ops-agent's relay container, which holds the bot token) and
  `busy-chat-admin-bot` (a plain bot, no agent); never add it to a
  profile of anything that runs an agent (test_egress_proxy pins this).

- `/etc/udev/rules.d/90-cloud-init-hook-hotplug.rules` belongs to cloud-init and
  may be written again: never edit it, our exception is the `91-` file from 011.
  `RUN=""` is invalid in udev rules; to reset the list use `RUN="/usr/bin/true"`.
- docker-ro: a read-only bind mount of `docker.sock` does not make it
  read-only (`connect()` is not a write); only the allowlist in
  `docker-ro/image/docker-ro.py` protects. The docker CLI honours
  `HTTP_PROXY` for `tcp://` hosts: a client with the egress proxy env needs
  `docker-ro` in `NO_PROXY`. Probe `HEAD` with `curl -I`, not `-X HEAD`
  (curl then waits for a body).
  Python's `http.server` (3.12+) collapses a leading `//` to `/` before the
  handler sees the path: a probe expecting `//x` to be refused gets 200.

## Security report / auto-fix map
- `scheduled-tasks/security-report.sh` (daily 05:15 UTC): Trivy scans the host
  and every running image, then `scripts/security-report-summarize.py`
  (classifier: fix routes, counts, CRITICAL/network, fix proposals) writes
  `/var/log/infra-vps-security/{latest.txt,state.json,fixes.json}` and sends
  Telegram via `scripts/notify-telegram.sh` (buttons = `reply_markup`).
- `scripts/security-fix-bot.py` (systemd `infra-vps-security-fix-bot`):
  Telegram long polling; button -> confirmation -> executor -> live status ->
  rescan with a summary. Log: `/var/log/infra-vps-security/fixes.log`.
- A component opts in with compose labels `infra-vps.fix=...` (see
  `docs/security-updates.md`). New fix type = executor in `EXECUTORS` +
  rule in `FIX_ACTIONS`/`plan_fixes`.
- `SECURITY_REPORT_TO_AGENT=on` (notify config, default off) hands the daily
  message to the ops-agent (`scripts/security-report-handoff.py`) instead of
  Telegram; the button rescan (`STATUS_TITLE`) and a failed hand-off still go
  to Telegram. Only *ready* proposals are in `fixes.json` (blocked ones exist
  only as text in the message).
- apt exits 0 when it upgraded nothing, and a kernel package never upgrades to
  a new ABI (new package name): host fixes go through the kernel metapackage and
  are verified with `dpkg-query` (`check_apt_result`).
- Agent requests (`scripts/agent_executor.py`, loaded by the bot; buttons
  `areq:*`): the agent writes only the tmpfs inbox; rules, pending approvals
  and results are root-written. Never mount rules/state into the agent, never
  let a rule match by prefix, never run a request through a shell.
  `python3 -I` does not put `scripts/` on `sys.path`: the bot loads the module
  by file path. The bot's stamp in 009 covers both files.
- A tmpfs that is bind-mounted into a container must not be remounted while
  the container runs: the container keeps the old one and the two sides stop
  seeing each other's files (009 only warns when the mount unit changes).

## Workflow for agents
1. Keep changes small and scripts explicit (bash + stdlib Python).
2. Run tests: `python3 -m unittest discover -s tests` (CI runs the same).
3. After every completed task update `CHANGELOG.md`, and the doc of the area
   you touched; add here any new trap that cost time.
