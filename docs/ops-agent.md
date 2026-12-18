# ops-agent: what infra-vps gives the server agent

The server agent lives in its own private repo (IavnFGV/ops-agent, stack
`/opt/dockge/stacks/ops-agent`). It reads its rules from plain-text files in
that repo's `instructions/` on every run. infra-vps provides its network
(`docs/egress-proxy.md`, profiles `ops-agent`, `ops-agent-relay`), read-only
Docker (`docs/docker-ro.md`), the root executor (`docs/agent-requests.md`)
and, since issue #11, the **feed** and the **security report route** below.

## Feed: `/var/lib/infra-vps/agent-feed` (agent: `/host/agent-feed`, read-only)

The agent's container cannot see host ports, users, SSH keys, certificates,
and has no way to GitHub (its egress allows only the model APIs). A
scheduled task collects those facts on the host as root and writes JSON:

| file | writer | when | what |
| --- | --- | --- | --- |
| `host.json` | `scheduled-tasks/agent-feed.sh` → `scripts/agent-feed.py` | every 15 min | TCP/UDP listeners with process, users with a login shell + SHA256 fingerprints of their `authorized_keys` (comments dropped: they hold e-mails), certificate `not_after`/`days_left` (`certbot/conf/live/*/cert.pem`), failed systemd units, disk `/`, memory, `reboot_required` |
| `github.json` | same | every 15 min | per repo of `AGENT_FEED_REPOS` (default: infra-vps, ops-agent, EnglishBot-with-agents, report-hub, tts-service): workflow runs and closed PRs of the last 48 h, open PRs; `summary` = merged PRs (from Dependabot), failed runs |
| `github-runs/<owner>__<repo>-<run id>.txt` | same (infra-vps#15) | once per failed run | for every failed run in the window: the failed jobs' log around the first `##[error]` (150 lines before, 15 after, timestamps dropped, ≤16k chars a job); the run in `github.json` gets `id`, `sha` and `logs` (this file's name); files of runs that left the window are removed; at most 10 new downloads per feed run |
| `security-report.json` | `scheduled-tasks/security-report.sh` → `scripts/security-report-handoff.py` | daily, only with `SECURITY_REPORT_TO_AGENT=on` | see below |

The folder is created by `009-setup-security-fix-bot.sh` (root 0755); the
ops-agent mounts it with `create_host_path: false`, so infra must be
deployed first. Files are 0644, written atomically.

**GitHub token.** `github.json` uses `GITHUB_FIX_TOKEN` from the notify
config (the same fine-grained PAT as the report's rebuild buttons). It never
leaves the host. Checked 2026-12-11: it reads Actions runs of all five repos
and PRs of the public ones; PRs of the private `ops-agent` give 403 (the
token lacks "Pull requests: read" there) — recorded as `prs_error` for that
repo. To fix: add *Pull requests: Read-only* (and keep *Actions: Read and
write*) for `ops-agent` in the token's settings on GitHub. Without any token
`github.json` is `{"error": "no GITHUB_FIX_TOKEN ..."}`.

**Token permissions for #15** (reads by request, logs, issues): *Contents:
Read-only* and *Actions: Read* on every repo of `AGENT_FEED_REPOS`, *Issues:
Read and write* on `AGENT_GITHUB_ISSUE_REPOS` (default the private
`ops-agent`). Checked 2026-12-18: public repos read fine; `ops-agent` gives
403 for contents and issues until the author adds them. Job logs are served by
a redirect to blob storage: `github_read.request` follows it without the
token (with it the storage answers 401).

CI logs are untrusted too: a PR from a fork prints its own text into them.

PR titles of public repos are written by strangers: the feed cuts them to
120 characters, and the agent's instructions treat them as data.

## Security report route (`SECURITY_REPORT_TO_AGENT`, default **off**)

Off (default, production today): nothing changes — the daily message with
buttons goes to Telegram as before.

`SECURITY_REPORT_TO_AGENT=on` in `config/notify.env` or
`/etc/infra-vps/notify.env` (or the environment of the task):
- Trivy scans and writes `latest.txt`/`state.json`/`fixes.json` as before;
- the message that would go to Telegram is written to
  `agent-feed/security-report.json` instead, with each ready fix proposal
  and its exact command `["infra-vps-security-fix", "run", "<id>"]`;
- the agent notices the new `id`, runs once with trigger `security-report`,
  and for fixes it wants calls `request_root` with that command: the
  executor (`AGENT_REQUESTS=on` needed) asks the author with buttons
  (Один раз / Всегда / Отклонить) and runs `security-fix-bot.py run <id>` as
  root. `infra-vps-security-fix` is a link in `/usr/local/sbin` made by 009.
  The executor's timeout is `AGENT_CMD_TIMEOUT` (900 s): a `github-workflow`
  fix that waits for a slow deploy may need more;
- the rescan after a pressed button (`STATUS_TITLE`) still answers in
  Telegram directly; a failed hand-off (feed folder missing) falls back to
  Telegram, so a report is never lost. Without a brain the agent leaves the
  hand-off waiting (one log line); a failed agent run sends the author a
  short "report arrived, see latest.txt".

Turn it on only after the agent has a brain and its relay bot works
(ops-agent README), and the executor is on. Off again = delete the line.

## Connect a new service to the agent

Add a file `instructions/<service>.md` to the ops-agent repo (Russian, plain
text, < 4 KB: every file goes into every model call). Template:

```markdown
# <Сервис> (стек `<stack>`, репо IavnFGV/<repo>)

Что делает в одну-две строки. Контейнеры: `<name>-1` — роль, сеть (edge / egress-<profile>),
healthcheck да/нет, сайт (если есть).

## Норма (данные <дата>)
- Сколько строк логов в сутки и какие (пример строки), что повторяется по расписанию.
- Ошибки, которые нормальны (429 от провайдера, короткие сбои Telegram, перезапуск при деплое).

## Тревога
- Не healthy / перезапуски; конкретные строки (`Traceback`, ...) и пороги (N за час).
- Чего не хватает (нет ежедневной строки бэкапа и т.п.).
- Отказы его egress-прокси вне минуты деплоя infra-vps.

## Без спроса
Ничего (агент только смотрит). Предложить заявкой: `docker restart <name>-1`.
```

Write "норма" from what the logs really show (`docker logs --since 24h`,
counts), not from what the service is supposed to do: the agent compares
numbers. Add the repo to `AGENT_FEED_REPOS` (default list in
`scripts/agent-feed.py`) if its CI should show up in the digest, and
`infra-vps.fix*` labels if its image findings should get a fix proposal
(`docs/security-updates.md`).
