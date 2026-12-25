# Egress proxy for isolated containers

Some containers run an agent (Codex CLI) over untrusted text: a parent's
scene idea, user reports, logs. A prompt injection can make the agent run a
command, and such a command could send `~/.codex/auth.json` anywhere.
Isolated containers therefore have no route to the internet at all; the only
way out is its profile's `egress-proxy`, which lets through only that
profile's domains (for Codex: OpenAI). A command can still read files inside
its container, but it cannot send them anywhere except those domains.

## Profiles: one proxy and one network per service kind

Different services need different domains: Codex needs OpenAI, the server
agent (ops-agent) needs OpenRouter. One shared list would open every domain
to every isolated container; `api.telegram.org` in a shared list would let an
injected Codex post its `auth.json` to an attacker's bot (the proxy sees only
the host, not whose bot it is). So `config/egress.yml` maps a **profile** —
one per isolated container, named `<stack>-<container>` — to its domains,
and every profile gets its own internal network and its own proxy, even when
two containers need the same domains. A container sits only on its own
network, so it can reach neither another profile's proxy nor other
containers. Only the risky container of a stack (the one running an agent)
is isolated; the rest of the stack (API, bot, worker) stays on `edge`.

```yaml
# config/egress.yml
englishbot-artist:  # network `egress-englishbot-artist`: heroine-artist
  - chatgpt.com
  - openai.com
  - oaistatic.com
  - oaiusercontent.com
report-hub-codex:   # network `egress-report-hub-codex`: codex-triager
  - chatgpt.com
  - ...           # the same OpenAI domains
ops-agent:        # network `egress-ops-agent`: IavnFGV/ops-agent `agent`
  - openrouter.ai
```

| profile | network | proxy service (`infra-vps` stack) | proxy address inside the network |
| --- | --- | --- | --- |
| `<profile>` | `egress-<profile>` | `egress-proxy-<profile>` | `http://egress-proxy:3128` |

One rule, no exceptions: profile `X` = network `egress-X`. Every proxy has
the alias `egress-proxy` in its own network: a service only chooses the
network, its env is the same everywhere.
(Rejected alternatives: Squid with a login per service — passwords inside
the containers it protects; rules by container IP — fragile; nftables by
destination IP — CDNs change IPs.)

## What infra-vps provides

- `scripts/egress-profiles.py` reads `config/egress.yml` (strict YAML subset,
  stdlib only): `profile:` lines with `  - domain` items, comments allowed.
  A domain also allows every subdomain (`chatgpt.com` -> `ab.chatgpt.com`).
  Only plain domains (`*.x.com`, a URL, `localhost` are errors); an empty
  profile, a duplicate, a bad profile name (`[a-z][a-z0-9-]*`) or anything
  else fails the deploy before anything changes. The proxy validates its
  domains again at start and refuses to start on an invalid or empty list.
- On every deploy `006-deploy-infra.sh`:
  1. generates `docker-compose.egress.yml` (gitignored) with one
     `egress-proxy*` service per profile and sets
     `COMPOSE_FILE=docker-compose.yml:docker-compose.egress.yml` in `.env`,
     so every `docker compose` in the repo dir sees the proxies;
  2. creates each profile's network with `--internal` and the label
     `infra-vps.egress-profile=<profile>` (`init-egress-network.sh`); an
     existing non-internal network with that name fails the deploy. An
     internal network has no gateway: direct connections fail
     (`Network is unreachable`) and outside names do not resolve (Docker's DNS
     still resolves names on the network, e.g. `egress-proxy`);
  3. builds the image once (all proxies share `infra-vps-egress-proxy:local`,
     `SECURITY_REFRESH`), removes leftovers of profiles that are gone
     (`prune-egress-profiles.sh`: their proxy containers are removed, their
     network too if nothing is attached, otherwise it is kept with a
     WARNING), starts all proxies and runs `check-egress.sh`.
- Each proxy: tinyproxy on Alpine (`egress-proxy/image/`), port `3128`, its
  domains in `EGRESS_DOMAINS`, attached to its profile's network and to the
  compose default network (internet side). No published ports, read-only root
  fs, non-root user, all capabilities dropped. The proxy compares the host
  name only, so a CONNECT to a bare IP is denied even if the IP belongs to an
  allowed service. HTTPS is allowed only as CONNECT to port 443.
- Decision log = each proxy container's stdout, rotated by Docker
  (json-file, 5 x 10 MB):

  ```text
  CONNECT ... Established connection to host "chatgpt.com" using file descriptor 6.
  NOTICE  ... Proxying refused on filtered domain "example.com"
  ```

  ```bash
  cd /workspaces/infra-vps
  docker compose logs --since 24h egress-proxy | grep 'refused on filtered'
  docker compose logs --since 24h egress-proxy-ops-agent
  ```

- `scripts/check-egress.sh` runs after every deploy and checks every profile
  from a throwaway container that is only on the profile's network: its first
  domain via the proxy gives CONNECT 200; a domain of another profile (the
  first one this profile does not also allow) gives 403; `example.com` gives
  403; a direct connection to `1.1.1.1` fails; DNS of `example.com` fails.
  Broken isolation fails the deploy; an unreachable own domain (OpenAI down)
  only warns. Run it by hand with `make check-egress`.
- Every proxy is a component of the daily security report (one shared image,
  listed as `infra-vps/egress-proxy,infra-vps/egress-proxy-<profile>`) with
  `infra-vps.fix=github-workflow` (`♻️ rebuild` button = infra deploy). The
  image is rebuilt weekly and its Alpine base is bumped by Dependabot.

## Contract for a service

```yaml
services:
  some-isolated-worker:
    environment:
      HTTPS_PROXY: http://egress-proxy:3128
      HTTP_PROXY: http://egress-proxy:3128
      NO_PROXY: localhost,127.0.0.1
    networks: [egress-myservice]   # only this one: the proxy cannot be bypassed

networks:
  egress-myservice:              # profile `myservice` in config/egress.yml
    external: true
    name: egress-myservice
```

Rules:

- The worker joins its profile's network and nothing else: no `edge`, no
  default network, no `ports`. Attaching any other network gives it a direct
  way out.
- Talking to other containers of the stack: put them on the same network too
  (they then lose their own internet access) or hand over data through
  volumes.
- Mount source code `:ro`; the agent's writes go to a dedicated volume.
- Need a new profile or a domain: open a PR to `config/egress.yml` saying who
  needs it and why. A new profile = a new block; its network appears on the
  next infra deploy, so deploy infra-vps before the service that uses it
  (an external network that does not exist yet fails the service's deploy).
  Never put a domain that accepts arbitrary uploads from anyone
  (`api.telegram.org`, pastebins, generic storage) into an agent's profile.
- Removing a profile: first move its services off the network, then remove
  the block. A deploy that finds the network still in use keeps it (with a
  WARNING) but removes the proxy: those services lose their way out.

## Users

| profile | container | repo |
| --- | --- | --- |
| `englishbot-artist` | `heroine-artist` | EnglishBot-with-agents |
| `report-hub-codex` | `codex-triager` | report-hub |
| `ops-agent` | `agent` (server agent; since 2026-12-11) | ops-agent (private) |
| `ops-agent-relay` | `relay` (Telegram relay of the server agent; since 2026-12-11) | ops-agent (private) |
| `busy-chat-admin-bot` | `admin-bot` (Telegram admin bot, no agent) | busy-chat |

Profile `ops-agent` = `openrouter.ai` + `chatgpt.com` + `auth.openai.com`
(brain `codex:<model>`: Codex endpoint and token refresh/device login; not
`openai.com` as a whole, not the upload domains). `api.telegram.org` is in
its own profile `ops-agent-relay`, used only by ops-agent's `relay`
container: it holds the bot token and sends only to the author; the agent
hands it plain text through a shared volume, never over a network, so a
tricked agent still cannot reach any bot API (ops-agent `opsagent/relay.py`).

`egress-ops-agent` also holds `docker-ro` (read-only Docker API for the agent,
`tcp://docker-ro:2375`, see `docs/docker-ro.md`). It has no other network, so
it adds no way out; `check-egress.sh` keeps probing that network as before.

The bot of `busy-chat-admin-bot` also sits on the stack's own
internal `bot-db` (PostgreSQL): neither network has a gateway, so the bot's only way
out is still its proxy.

ops-agent checks its own isolation on every deploy (`deploy/verify.sh`:
`docker inspect` -> only `egress-ops-agent`, read-only, no root, no
docker.sock; from inside: `1.1.1.1:443` unreachable, no outside DNS).

## What it does not protect

- Data sent to an allowed domain. `oaiusercontent.com` holds uploaded files,
  so an injected command could still upload to OpenAI. Keep the list minimal.
- Reading secrets inside the container: give the worker only what it needs.
- Containers that are not only on an `egress*` network: the contract is opt-in.

## Checked on the server (2026-12-10)

`codex exec --dangerously-bypass-approvals-and-sandbox` (codex-cli 0.174.0)
works through `HTTPS_PROXY` and contacts only `chatgpt.com:443` and
`ab.chatgpt.com:443`. With the tinyproxy image: `chatgpt.com`,
`ab.chatgpt.com`, `api.openai.com` CONNECT 200; `example.com` and `1.1.1.1`
via the proxy 403; direct `1.1.1.1:443` curl exit 7; DNS of `example.com`
curl exit 6.

Per-container profiles (2026-12-10): `check-egress.sh` 15/15 OK over three
profiles (own domain 200, other profile's domain 403); from heroine-artist and
codex-triager on their own networks `chatgpt.com` 200, `example.com` 403,
`codex exec` answers; codex-triager no longer resolves heroine-artist
(`EAI_AGAIN`). Removing a profile from the file pruned its unused proxy and
network on the next deploy.
