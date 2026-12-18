# Agent requests: root commands by rules and Telegram buttons

The server agent (IavnFGV/ops-agent, uid 10001, read-only, network
`egress-ops-agent` only) never gets root. When it needs a root action
(`docker compose ... up -d`, `apt-get`, `fail2ban-client ... banip`,
`systemctl restart`) it **writes a request**; the executor runs it when an
allow rule covers it, or asks the author in Telegram. Issue #8.

The executor is part of the security-fix bot (`scripts/security-fix-bot.py`,
systemd `infra-vps-security-fix-bot`, root): same Telegram bot, same admin
check. Code: `scripts/agent_executor.py`. It reads nothing but the inbox, the
rules and its own state, never logs, so text in logs cannot steer it. The
buttons are served by the executor, not the agent, so a fooled agent cannot
press them itself.

**Off by default.** Turn it on with `AGENT_REQUESTS=on` in the notify config,
then restart the bot (see "Turning it on").

## Who can write what

| Path (host) | Owner, mode | In the agent | Written by |
|---|---|---|---|
| `/var/lib/infra-vps/agent-requests/inbox` | tmpfs 1 MiB, 256 inodes, `10001:10001` 0700, noexec | `/host/agent-requests/inbox`, read-write (its only writable mount) | agent: requests |
| `/var/lib/infra-vps/agent-requests/results` | `root:10001` 0750, files 0640 | `/host/agent-requests/results`, read-only | executor |
| `/var/lib/infra-vps/agent-executor/state.json` | root 0700 / 0600 | not mounted | executor: pending approvals, counters |
| `/etc/infra-vps/agent-allow.json` | root 0600 | not mounted | executor ("Always") or the author by hand |
| `/var/log/infra-vps-security/fixes.log` | root | read-only (whole report dir) | journal of every request and decision (`agent-request ...` lines) |

The agent can write only into the inbox, so it can neither add a rule nor
approve nor fake a result. The inbox is its own small tmpfs (systemd unit
`var-lib-infra\x2dvps-agent\x2drequests-inbox.mount`, `Before=docker.service`,
written by `009-setup-security-fix-bot.sh`): a full inbox cannot fill the
disk, and hard links to host files are impossible across filesystems. The
directory under the mount is root 0700: if the tmpfs is not mounted nothing
can be written there, and ops-agent's deploy refuses to start.

Root actions never go through `docker-ro` (#7): it stays read-only.

## Request format (for the agent, #10/#11)

Write the JSON under a temporary name (anything not ending in `.json`, e.g.
`.<id>.tmp`), then rename it to `<id>.json` in the inbox:

```json
{"id": "20261211T031500Z-1a2b3c4d",
 "argv": ["docker", "compose", "--project-directory", "/opt/dockge/stacks/hello-test", "up", "-d"],
 "reason": "hello-test is exited since 02:10, logs show OOM; restart",
 "service": "hello-test"}
```

- `id`: `[A-Za-z0-9][A-Za-z0-9_-]{0,63}`, equal to the file name, never reused
  (a used id is dropped, the first result stays).
- `argv`: list of 1..32 strings, printable ASCII only (no control, Unicode,
  invisible characters), each up to 512, the whole command up to 2000
  characters. **Executed without a shell**: `"a; b"` is one argument.
  `argv[0]` is a bare command name looked up in
  `/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`. Arguments
  must not mention `agent-requests` (the agent writes there). Working directory
  is `/`: use `docker compose --project-directory <dir>` (or `-f`).
- `reason`: required, shown to the author as "со слов агента", 500 chars.
- `service`: optional, `[A-Za-z0-9._-]{0,64}`.
- No other fields; the file must be a regular file of uid 10001, one link,
  at most 8 KiB. Anything else gets an `invalid` result.

Client in ops-agent: `opsagent/requests.py` (`submit`, `result`, `wait`) and
`python -m opsagent request --reason TEXT [--service NAME] [--wait S] -- CMD ...`.

## Result format

`results/<id>.json`, rewritten as the request moves on:

```json
{"id": "...", "status": "done", "decision": "once", "argv": [...],
 "exit_code": 0, "output": "last 4000 characters", "received": "...Z", "finished": "...Z"}
```

| status | decision | meaning |
|---|---|---|
| `pending` | `waiting` | asked in Telegram; `expires` says until when |
| `done` / `failed` | `rule`, `once`, `always` | ran; `exit_code` (null on timeout), `output` |
| `rejected` | `reject`, `too-many-pending` | the author said no / 5 requests already wait |
| `expired` | `timeout` | no answer in time (= refusal) |
| `invalid` | `invalid` | `error` says what is wrong; nothing ran, nobody was asked |
| `failed` | `executor-error` | the executor broke on it; see `fixes.log` |

## What happens to a request

1. Before every `getUpdates` (every ≤10 s while on) the bot takes the inbox
   files (up to 20 per round), copies each into its root-only state and
   deletes the file. Files not named `<id>.json` are ignored (deleted after 10 min).
2. A rule matches and fewer than `AGENT_AUTO_PER_HOUR` automatic runs happened
   in the last hour -> it runs, one Telegram line `🤖 Агент, по правилу: <cmd> — ✅ сделано`.
3. Otherwise a message: the command exactly as it will run (`shlex.join`),
   the service, the reason, and buttons **✅ Один раз / ♾ Всегда / ✖ Отклонить**
   (no "Always" for interpreters and wrappers: `bash`, `sh`, `python*`, `env`,
   `sudo`, `xargs`, `find`, `timeout`, `nsenter`..., or arguments with `{`/`}`).
4. A press is accepted only from `TELEGRAM_CHAT_ID` by a user in
   `TELEGRAM_ADMIN_IDS` (as the report buttons), only on the message that
   showed this request (message id and the shown command must match), only
   once (the pending entry is removed before anything runs; a second press:
   "уже обработана"), and only before it expires.
5. "Always" stores the request's **exact argv** as a rule, then runs it.
   Output: the message turns into the status, plus a separate message with
   the last lines (the full output is in `fixes.log`).
6. No answer in `AGENT_REQUEST_TTL` seconds -> `expired`, the message says so.

Commands run as root with `cwd=/`, stdin `/dev/null`, environment only
`PATH`, `LANG=C.UTF-8`, `HOME=/root` (no bot secrets), timeout
`AGENT_CMD_TIMEOUT`. A long command blocks the bot meanwhile, like a fix.

## Rules

`/etc/infra-vps/agent-allow.json` (root 0600; grows from "Always" presses):

```json
{"rules": [
 {"argv": ["systemctl", "restart", "nginx"], "added": "2026-12-11T08:00:00Z", "by": "123", "request": "..."},
 {"argv": ["fail2ban-client", "set", "sshd", "banip", "{ip}"]}
]}
```

A rule matches only a request with **exactly as many arguments**, each equal
byte for byte, or, where the rule element is a whole placeholder, valid for it:

| placeholder | accepts |
|---|---|
| `{name}` | `[A-Za-z0-9][A-Za-z0-9_.-]{0,63}` (no leading `-`, no `/`, no spaces) |
| `{int}` | `[0-9]{1,9}` |
| `{ip}` | one IPv4/IPv6 address in canonical form (no prefix, no leading zeros) |
| `{pkg}` | Debian package name, as the apt-upgrade fix |

There are no prefixes, no "rest of the arguments", no partial placeholders
(`x{name}` makes the rule invalid). `argv[0]` must be a literal command name and
not an interpreter/wrapper. Invalid rules are ignored with a line in
`fixes.log`; an unreadable file means no rules at all, and "Always" refuses to
overwrite it. Placeholders are only for rules written by hand; "Always" never
generalises. Check a request without running it:

```bash
sudo python3 /workspaces/infra-vps/scripts/security-fix-bot.py agent-check /path/to/<id>.json
```

## GitHub requests (#15): reads and an issue, no button

Same inbox, same results, but no command runs and nobody is asked. The
executor holds `GITHUB_FIX_TOKEN`; the agent gets text. Code:
`scripts/github_read.py` (shared with the feed).

```json
{"id": "20261218T120000Z-ab12cd34", "reason": "Deploy Infra #122 failed in test_agent_feed",
 "github": {"op": "file", "repo": "IavnFGV/infra-vps", "path": "tests/test_agent_feed.py",
            "ref": "main", "first": 50, "last": 120}}
```

| op | fields | result `output` |
|---|---|---|
| `file` | `repo`, `path`, optional `ref` (default `main`), `first`, `last` | numbered lines (a directory: its entries) |
| `diff` | `repo`, `base`, `head` | unified diff, cut at 60k chars |
| `log` | `repo`, `run` (run **id** from `github.json`) | the failed jobs' log around the first error |
| `issue` | `repo`, `title` (≤120), `body` (Markdown, ≤6000) | the issue URL; the author gets a Telegram note |

- Reads only in `AGENT_FEED_REPOS`, issues only in `AGENT_GITHUB_ISSUE_REPOS`
  (default the private `IavnFGV/ops-agent`: in a public repo a fooled agent
  would publish whatever it was told to). Title gets `[ops-agent] `, body a
  footer saying a model wrote it.
- Paths and refs are checked (`[A-Za-z0-9._/@+-]`, no `..`, no leading `-`
  or `/`); every API path is built by the executor, never taken from the
  request. Only GET, except the one `POST /issues`.
- No code changes, branches or PRs: a push to a branch runs workflows, and a
  merge is a deploy. The fix goes from the issue through the author.
- Results: `status` `done`/`failed`, `decision` `github` (or `invalid`,
  `rate-limit`, `github-off`, `no-token`), `github` = the request without the
  body, `output` up to 60k chars.

## Settings (notify config)

In `config/notify.env` (committed) or `/etc/infra-vps/notify.env` (host only):

| key | default | |
|---|---|---|
| `AGENT_REQUESTS` | `off` | `on` = answer requests |
| `AGENT_REQUEST_TTL` | `1800` | seconds without an answer -> expired |
| `AGENT_AUTO_PER_HOUR` | `10` | automatic (rule) runs per hour; beyond it the bot asks |
| `AGENT_MAX_PENDING` | `5` | waiting requests; more -> `rejected` |
| `AGENT_CMD_TIMEOUT` | `900` | seconds per command |
| `AGENT_GITHUB` | `on` | `off` = refuse GitHub requests (#15) |
| `AGENT_GITHUB_PER_HOUR` | `30` | GitHub reads per hour |
| `AGENT_GITHUB_ISSUES_PER_DAY` | `3` | issues per day |
| `AGENT_GITHUB_ISSUE_REPOS` | `IavnFGV/ops-agent` | where issues may go (keep it private) |
| `AGENT_FEED_REPOS` | the five service repos | where reads may go (also the feed's list) |

## Turning it on

```bash
ssh vps1
echo 'AGENT_REQUESTS=on' | sudo tee -a /etc/infra-vps/notify.env && sudo chmod 600 /etc/infra-vps/notify.env
sudo systemctl restart infra-vps-security-fix-bot
# a test request from inside the agent; the bot asks in Telegram
docker exec ops-agent-agent-1 python -m opsagent request --wait 600 \
  --reason "test of the executor" -- fail2ban-client status sshd
```

Off again: remove the line, restart the bot. Requests then stay in the inbox
(tmpfs, gone on reboot) without results.
