# Changelog

Newest first. What changed and why; details are in `docs/` and git history.

## 2026-12-25 — cloud-init не принимает veth Docker за сетевую карту (ops-agent#2)
- Почему: правило udev от cloud-init ловит любой интерфейс с MAC `86:*`, у части veth Docker он такой же, и
  `cloud-init-hotplugd.service` падал при деплое. Правка от 18.12 внесена руками в файл cloud-init, он может его перезаписать.
- `011-setup-cloud-init-hotplug.sh` (деплой и установка нового сервера) кладёт рядом свой файл
  `91-infra-vps-cloud-init-veth.rules`; файл cloud-init не меняется, настоящие карты работают как раньше.
- В cloud-init это не исправлено: PR 6935 закрыт без слияния. Подробности: `docs/cloud-init-hotplug.md`.

## 2026-12-25 — выпуск не спотыкается о файл сервиса от root
- Первая регистрация нового сервиса (`sudo infra-vps-register`) оставляла `nginx/sites/<сервис>.conf` за root, и следующий
  выпуск infra-vps обрывался на середине: «Permission denied». Теперь файл сразу принадлежит владельцу checkout, а уже
  созданный от root выпуск заменяет сам. Руками на сервере ничего менять не нужно.

## 2026-12-25 — выход в Telegram для админ-бота busy-chat
- Новый профиль `busy-chat-admin-bot` (только `api.telegram.org`) для контейнера `admin-bot`. Агента в нём нет.
  Выпустить до того, как в busy-chat появится токен бота: без этой сети бот остаётся выключенным.

## 2026-12-24 — подготовка к busy-chat: большие файлы, звонки, безопасная отправка на Drive
- Карточка сервиса: `CLIENT_MAX_BODY_SIZE` (предел nginx был 20 МБ на всех) и `X_FRAME_OPTIONS`
  (звонок в веб-версии открывается в iframe, общий `DENY` его запрещал).
- `drive-sync-push`: на Drive лежит метка сервера-владельца. Новый сервер с пустой папкой больше не
  сотрёт копии: сначала `--restore`, потом `--claim`. Повторный запуск поверх идущего пропускается.
- Деплой обновляет `infra-vps-register*` и `infra-vps-sync-scheduled-tasks` в `/usr/local/bin`: на сервере
  лежала копия от июня, новые поля карточки она бы потеряла.
- Задача отправки сама обновляет `/usr/local/bin/drive-sync-push` из репозитория.
- ops-agent видит CI репозитория busy-chat (`AGENT_FEED_REPOS`).
- fail2ban `nginx-4xx` не считает `/_matrix/client/`: 404 там обычный ответ «ещё не задано».

## 2026-12-24 — исправление для ядра действительно ставит ядро (ops-agent#3)
- Почему: заявка агента «закроет 56 из 56» отработала с кодом 0 и ничего не обновила. Отчёт предлагал
  обновить сам уязвимый пакет `linux-modules-7.0.0-48-generic`, а новое ядро — это пакеты с другим именем.
- Для находок в ядре предлагается установленный метапакет (`linux-image-virtual`), он приносит новое ядро.
- После apt бот проверяет, что нужные версии стоят (для ядра ещё образ и initrd в `/boot`); иначе
  «❌ Не удалось» и список. `--no-remove`: apt остановится, если для обновления надо что-то удалить.
- Ядро установлено, но перезагрузки ещё не было: отчёт так и пишет и повторно исправление не предлагает.
- Отдельный тип заявки `kernel-upgrade` не нужен: права, кнопка автора и `fixes[].command` те же.

## 2026-12-18 — агент сам разбирает падения CI (#15)
- Почему: агент увидел падение Deploy Infra #122, но без логов и исходников не мог найти
  причину, автор копировал их руками. Агент предложил чтение GitHub, PR и автопродолжение.
  PR не делаем (push ветки запускает workflows, merge = deploy), всё остальное сделано.
- Фид: для каждого упавшего прогона в окне файл `agent-feed/github-runs/<repo>-<run id>.txt` с логом
  упавших job'ов вокруг первой ошибки; у прогона в `github.json` появились `id`, `sha`, `logs`.
- Исполнитель: запросы `github` в том же inbox, без кнопки: `file`, `diff`, `log` по репозиториям
  `AGENT_FEED_REPOS` и `issue` только в приватный `ops-agent` (3 в сутки, автору приходит заметка).
  Общий код в `scripts/github_read.py`; редирект логов идёт без токена (с ним хранилище отвечает 401).
- #122 сам по себе: тест фида держал фиксированную дату 2026-12-10, а окно 48 ч; даты теперь от «сейчас».
- Токен `GITHUB_FIX_TOKEN`: автор добавил Contents: Read-only и Issues: Read and write, доступ к
  пяти репозиториям сервисов. Проверено вживую: чтение и diff по приватному `ops-agent` работают,
  issue создавать можно. Таблица прав в `docs/ops-agent.md`.

## 2026-12-11 — ops-agent включён на сервере
- ops-agent: свой CI-ключ у deploy, мозг `codex:auto` + бесплатные OpenRouter, бот-посредник
  (подробности в CHANGELOG ops-agent). `GITHUB_FIX_TOKEN` получил Pull requests: Read-only.
- На сервере в `/etc/infra-vps/notify.env`: `AGENT_REQUESTS=on` (заявка «Один раз» проверена вживую) и
  `SECURITY_REPORT_TO_AGENT=on` (проверено передачей сегодняшнего отчёта: агент разобрал его и сам подал
  заявку `infra-vps-security-fix run <id>` на пересборку tts-service). Выключить = удалить строку.
- Mini App с панелью сервера (только просмотр) — #13, на обсуждение.
- AGENTS.md: ECDSA-отпечаток для drone-ssh; `/etc/infra-vps/notify.env` — необязательный override.
## 2026-12-11
- Server agent as the single notification point, infra side (issue #11):
  scheduled task `agent-feed` (every 15 min, `scripts/agent-feed.py`) writes
  `/var/lib/infra-vps/agent-feed/{host.json,github.json}` for the ops-agent
  (read-only mount): listeners, login users + key fingerprints (no comments),
  certificate expiry, failed units, disk/memory; workflow runs and PRs of the
  five service repos over 48 h, read with `GITHUB_FIX_TOKEN` on the host (the
  agent's egress stays model-only). Security report: new flag
  `SECURITY_REPORT_TO_AGENT` (**default off** = unchanged Telegram message
  with buttons); on = the message goes to `agent-feed/security-report.json`
  with each ready fix's command `infra-vps-security-fix run <id>` (a link to
  `security-fix-bot.py` installed by 009) for the agent's root requests; the
  button rescan and a failed hand-off still go to Telegram. Template for a
  service's agent instructions: `docs/ops-agent.md`.
- Egress for the server agent v1 (issue #10): profile `ops-agent` gains
  `chatgpt.com` and `auth.openai.com` (brain `codex:<model>` on the ChatGPT
  subscription: Codex endpoint, token refresh, device login; not the whole
  `openai.com`, not the upload domains). New profile `ops-agent-relay`
  (`api.telegram.org` only) for ops-agent's `relay` container, which holds the
  agent's bot token and sends only to the author; the agent talks to it through
  a shared volume, never joins that network. The test now pins: Telegram only
  in `ops-agent-relay`, and that profile has nothing else.
- Executor of the server agent's root requests (issue #8), inside the
  security-fix bot (`scripts/agent_executor.py`), **off by default**
  (`AGENT_REQUESTS=on` in the notify config). The agent writes
  `{id, argv, reason, service}` into a 1 MiB tmpfs inbox owned by uid 10001
  (systemd mount unit from `009-setup-security-fix-bot.sh`); results come back
  in a root-written folder mounted read-only. A request is argv, run without a
  shell with a clean environment. Rules (`/etc/infra-vps/agent-allow.json`,
  root only) match the whole argv: literals or whole-element placeholders
  `{name} {int} {ip} {pkg}`, never prefixes; "Always" stores the exact argv
  and is not offered for interpreters/wrappers. Otherwise Telegram asks
  (Один раз / Всегда / Отклонить): admin only, one-time nonce bound to the
  message that showed the command, no replays, TTL 30 min -> refusal, at most
  10 automatic runs per hour and 5 waiting requests. Journal: `fixes.log`.
  Report buttons unchanged. Docs: `docs/agent-requests.md`.
- Read-only Docker API for the server agent (issue #7): service `docker-ro`
  (own stdlib Python proxy, `docker-ro/image/`) holds `docker.sock` and is
  only on `egress-ops-agent` (no default network, no ports), address
  `tcp://docker-ro:2375`. Passes only GET of ping/version/info, containers
  list/inspect/logs, events, images list/inspect; inspect `Env` values are
  redacted; methods other than GET/HEAD, bodies, Upgrade, unknown query keys
  and odd paths get 403. Chosen over tecnativa/docker-socket-proxy because
  its per-section GET opens `archive`/`export` (files of any container),
  `attach/ws` and other services' secrets in inspect. `006-deploy-infra.sh`
  writes `DOCKER_GID` to `.env`, builds it with `SECURITY_REFRESH`, starts it
  and runs `scripts/check-docker-ro.sh` (reads 200, 23 forbidden requests
  403, not resolvable from `edge`; failure fails the deploy). Dependabot for
  its Alpine base. Docs: `docs/docker-ro.md`.
- Server agent repo IavnFGV/ops-agent (issue #9, private): skeleton stack
  `/opt/dockge/stacks/ops-agent`, deployed by its own CI like report-hub but
  cloned with a read-only deploy key. Container `agent` on `egress-ops-agent`
  only, uid 10001, read-only, no capabilities, no docker.sock, read-only
  journal / nginx host log / security report / fail2ban.log; verified on every
  deploy by its `deploy/verify.sh`. Not registered (no domain, not on `edge`).
  Here: `010-setup-fail2ban.sh` switches `/etc/logrotate.d/fail2ban` to
  `copytruncate`, because a single-file bind mount would keep the rotated
  inode. Docs: `server-layout.md`, `gitops-services.md`, `egress-proxy.md`,
  `fail2ban.md`.
- fail2ban for nginx (issue #12): jails `nginx-scan` (3 scanner-path requests
  such as `/.env`, `/.git/`, `*.php`, `/boaform` answered 4xx in 1 h -> 1 day)
  and `nginx-4xx` (100 x 400/403/404/405/444 in 10 min -> 1 h; ACME,
  favicon, robots, 401, 429 not counted). Bans go into iptables chain
  `DOCKER-USER` (tcp 80,443): published container ports are forwarded, INPUT
  never sees them. Never banned, added for all jails: Docker networks
  (IPv6 clients appear as the bridge gateway), the server's own addresses,
  Telegram webhook ranges. nginx now writes a second access log to
  `/var/log/infra-vps-nginx/access.log` (logrotate, 14 days): the `docker
  logs` copy is lost on every deploy because nginx is recreated, which is
  also why thresholds could not be checked against days of history (only
  minutes were left) and are deliberately loose. Installed by the same
  `010-setup-fail2ban.sh` (bootstrap + every deploy). Details:
  `docs/fail2ban.md`. First deploy put the jump into INPUT (a
  `chain=DOCKER-USER` banaction argument is overridden by jail.conf's
  `action_`); fixed by the jail option `chain = DOCKER-USER`.

## 2026-12-10
- Egress: one profile per isolated container, one naming rule. `codex`
  (shared by EnglishBot heroine-artist and report-hub codex-triager on network
  `egress`) is replaced by `englishbot-artist` and `report-hub-codex`
  (networks `egress-englishbot-artist`, `egress-report-hub-codex`, same OpenAI
  domains); the `codex -> egress` exception is gone from `egress-profiles.py`.
  Reason: the config should read as "container -> where it may go", and two
  Codex containers that read untrusted text should not see each other (after
  the move triager cannot even resolve heroine-artist). Moved without losing
  OpenAI: new profiles, then both services, then removal. First names
  `englishbot`/`report-hub` were renamed before use, since report-hub has
  four containers and only codex-triager is isolated; that deploy also showed
  profile removal live (unused proxies and networks pruned). The old empty
  `egress` network has no profile label, so the deploy never touches it; it
  was removed by hand.
- Egress profiles (issue #6): `config/egress.yml` (profile -> domains)
  replaces `config/egress-allowlist.txt`; every profile gets its own internal
  network and its own tinyproxy (same image), generated on deploy by
  `scripts/egress-profiles.py` into `docker-compose.egress.yml` (wired in via
  `COMPOSE_FILE` in `.env`). `codex` keeps network `egress` and service
  `egress-proxy`; others get `egress-<profile>` / `egress-proxy-<profile>`,
  alias `egress-proxy` inside their network. First new profile: `ops-agent`
  (`openrouter.ai`). `check-egress.sh` checks every profile, including that
  another profile's domain is 403; a removed profile loses its proxy
  (`prune-egress-profiles.sh`; its network too, unless still in use - then a
  warning). Reason: the server agent needs other domains, and a shared list
  would open them (worst: `api.telegram.org`) to Codex containers that read
  untrusted text. heroine-artist and codex-triager checked before and after
  the deploy (CONNECT and `codex exec`), no changes in their repos.
- fail2ban for SSH is back (`scripts/010-setup-fail2ban.sh`, run by bootstrap
  and every infra deploy): 5 failures in 10 min -> 1 h ban, doubling for
  repeat offenders up to a week; localhost and WireGuard never banned.
  Reason: it was dropped on 2026-05-31 together with `harden-server.sh` (only
  the SSH hardening moved into `001-setup-server.sh`), so this server never had
  it, with ~4k failed-login lines a day. Checked against the server journal
  before deploy (~320k matching lines). Details: `docs/fail2ban.md`.
- Egress proxy for isolated containers (issue #5): internal Docker network
  `egress` (`init-egress-network.sh`, deploy refuses a non-internal one) and
  service `egress-proxy` (tinyproxy, `egress-proxy/image/`) whose only allowed
  hosts are `config/egress-allowlist.txt` (domain + subdomains; starts with
  chatgpt.com, openai.com, oaistatic.com, oaiusercontent.com). Decision log
  on stdout, rotated by Docker. Every deploy runs `check-egress.sh`
  (allowed 200, other 403, no direct route, no DNS) and fails on broken
  isolation. The image follows the repo rules (`SECURITY_REFRESH`, compose
  label, `infra-vps.fix=github-workflow`, Dependabot). Reason: Codex in
  EnglishBot `heroine-artist` and report-hub `codex-triager` reads untrusted
  text with the sandbox off; without this an injected command could send
  `auth.json` anywhere. Contract: `docs/egress-proxy.md`.

## 2026-12-01
- Telegram security messages rewritten in plain Russian: verdict line first
  ("what do I need to do"), changes in one line each, one line per component
  saying what closes its findings, no CVE lists (they stay in `latest.txt`).
  Reason: the English message with per-CVE lines, fix routes and counts was
  unreadable ("простыня"); a day with only an OS update (rsyslog) looked as
  cryptic as a real problem. Full report file unchanged.
- fix-bot: the result message carries the last 3 lines of output (15 on
  failure) instead of up to 3000 chars; rescan title `📋 После исправления`.
- Scan errors from `security-report.sh` are in Russian.

## 2026-11-23
- Dockge now runs our image `infra-vps-dockge:local` (`dockge/image/Dockerfile`:
  `louislam/dockge:1` + `apt-get upgrade`, which also updates docker CLI and
  compose from Docker's repo), built by `007-install-dockge.sh` on every infra
  deploy. Upstream has not released since 2025-03 and its security issues are
  unanswered. Findings 218 -> 115, CRITICAL 15 -> 6; the rest is Dockge's own
  npm deps (needs upstream). Dockge got the auto-fix label.
  The image has `LABEL infra-vps.local-build="true"` so the report counts it as
  ours (`docker build` images lack compose's project label).
- Telegram auto-fix buttons for the security report: classifier proposals per
  component (`github-workflow`, `compose-rebuild`, `compose-pull`,
  `apt-upgrade`), `scripts/security-fix-bot.py` as a systemd service with
  chat/user check, confirmation, live status (steps, GitHub run link, job
  states), result message, and a rescan that always sends a summary with the
  fixed component first. GitHub token: `GITHUB_FIX_TOKEN` in
  `config/notify.env` (fine-grained PAT, Actions rw on infra-vps, tts-service,
  EnglishBot-with-agents). First live fix: tts-service redeploy, OK.
- Security report: unique CVE and package counts, fix route per finding
  (rebuild / deps / upstream / host), CRITICAL with network-exploitable
  (CVSS AV:N) count, Telegram lists non-critical findings per package.
- nginx and tts-service: per-build `SECURITY_REFRESH` (was ISO week in tts,
  absent in nginx), so a rebuild always applies the latest OS fixes.
- Fixed: `HEARTBEAT_WEEKDAY=""` enabled the Monday heartbeat instead of
  disabling it; `decrypt-value.sh`/`encrypt-value.sh` failed without `HOME`.
- Context: the 2026-11-23 report showed 56 new HIGH in tts-service — Debian
  published krb5 1.21.3-5+deb13u2 after the image was built; closed by a rebuild.

## 2026-11-22
- Automatic security updates: unattended-upgrades + needrestart + nightly
  reboot window on the host (`008-setup-auto-updates.sh`), daily Trivy report
  with Telegram, Dependabot with auto-merge in service repos, weekly rebuilds.
- Telegram notifications configured (encrypted config in `config/notify.env`).
