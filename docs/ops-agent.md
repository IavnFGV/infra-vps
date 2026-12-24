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
| `github.json` | same | every 15 min | per repo of `AGENT_FEED_REPOS` (default: infra-vps, ops-agent, EnglishBot-with-agents, report-hub, tts-service, busy-chat): workflow runs and closed PRs of the last 48 h, open PRs; `summary` = merged PRs (from Dependabot), failed runs |
| `github-runs/<owner>__<repo>-<run id>.txt` | same (infra-vps#15) | once per failed run | for every failed run in the window: the failed jobs' log around the first `##[error]` (150 lines before, 15 after, timestamps dropped, ≤16k chars a job); the run in `github.json` gets `id`, `sha` and `logs` (this file's name); files of runs that left the window are removed; at most 10 new downloads per feed run |
| `security-report.json` | `scheduled-tasks/security-report.sh` → `scripts/security-report-handoff.py` | daily, only with `SECURITY_REPORT_TO_AGENT=on` | see below |

The folder is created by `009-setup-security-fix-bot.sh` (root 0755); the
ops-agent mounts it with `create_host_path: false`, so infra must be
deployed first. Files are 0644, written atomically.

**GitHub token.** The feed, the report's rebuild buttons and the agent's
GitHub requests (#15) use one fine-grained PAT, `GITHUB_FIX_TOKEN` from the
notify config. It never leaves the host. Permissions (set 2026-12-18):

| permission | access | used by |
|---|---|---|
| Actions | Read and write | runs in `github.json`, job logs; dispatch of rebuild workflows (report buttons) |
| Contents | Read-only | agent requests `file`, `diff` |
| Issues | Read and write | agent request `issue` (the executor allows only `AGENT_GITHUB_ISSUE_REPOS`) |
| Pull requests | Read-only | PRs in `github.json` |
| Metadata | Read-only | required by GitHub |

Repository access: *Only select repositories* — the five of
`AGENT_FEED_REPOS`; not *All repositories*, so a leaked token reaches no more
than these. Checked live 2026-12-18 from the agent's container: `file`/`diff`
on the private `ops-agent` and on `tts-service` work, issue creation in
`ops-agent` is allowed, `github.json` has no `runs_error`/`prs_error` for any
repo. Without any token `github.json` is `{"error": "no GITHUB_FIX_TOKEN ..."}`.

Job logs are served by a redirect to blob storage: `github_read.request`
follows it without the token (with it the storage answers 401).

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
