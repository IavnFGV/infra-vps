# Egress proxy for isolated containers

Some containers run an agent (Codex CLI) over untrusted text: a parent's
scene idea, user reports, logs. A prompt injection can make the agent run a
command, and such a command could send `~/.codex/auth.json` anywhere.
Isolated containers therefore have no route to the internet at all; the only
way out is `egress-proxy`, which lets through only allowlisted domains
(OpenAI). A command can still read files inside its container, but it cannot
send them anywhere except OpenAI.

## What infra-vps provides

- Docker network `egress`, created with `--internal` by
  `scripts/init-egress-network.sh` on every infra deploy. An internal
  network has no gateway: direct connections fail (`Network is unreachable`)
  and outside names do not resolve (Docker's DNS still resolves container
  names on the network, e.g. `egress-proxy`). If a non-internal network named
  `egress` exists, the deploy fails instead of using it.
- Service `egress-proxy` in `docker-compose.yml` (tinyproxy on Alpine,
  `egress-proxy/image/`), alias `egress-proxy`, port `3128`, attached to
  `egress` and to the compose default network (internet side). No published
  ports, read-only root fs, non-root user, all capabilities dropped.
- Allowlist `config/egress-allowlist.txt`: one domain per line, it also
  allows every subdomain (`chatgpt.com` -> `chatgpt.com`, `ab.chatgpt.com`).
  The proxy compares the host name only, so a CONNECT to a bare IP is denied
  even if the IP belongs to OpenAI. HTTPS is allowed only as CONNECT to port
  443. A line that is not a plain domain (`*.x.com`, a URL) or an empty list
  makes the proxy fail at start, so a typo never silently opens or closes
  everything.
- Decision log = the container's stdout, rotated by Docker (json-file,
  5 x 10 MB):

  ```text
  CONNECT ... Established connection to host "chatgpt.com" using file descriptor 6.
  NOTICE  ... Proxying refused on filtered domain "example.com"
  ```

  ```bash
  cd /workspaces/infra-vps
  docker compose logs --since 24h egress-proxy | grep 'refused on filtered'
  ```

- `scripts/check-egress.sh` runs after every deploy from a throwaway container
  that is only on `egress`: an allowed domain via the proxy gives CONNECT 200,
  `example.com` gives 403, a direct connection to `1.1.1.1` fails and DNS of
  `example.com` fails. Broken isolation fails the deploy; an unreachable
  allowed domain (OpenAI down) only warns. Run it by hand with
  `make check-egress`.
- The image is built by `006-deploy-infra.sh` with `SECURITY_REFRESH`, rebuilt
  weekly, Alpine base bumped by Dependabot, scanned by the daily security report
  and labelled `infra-vps.fix=github-workflow` (`♻️ rebuild` button).

## Contract for a service

```yaml
services:
  some-isolated-worker:
    environment:
      HTTPS_PROXY: http://egress-proxy:3128
      HTTP_PROXY: http://egress-proxy:3128
      NO_PROXY: localhost,127.0.0.1
    networks: [egress]        # only this one: the proxy cannot be bypassed

networks:
  egress:
    external: true
    name: egress
```

Rules:

- The worker joins `egress` and nothing else: no `edge`, no default network,
  no `ports`. Attaching any other network gives it a direct way out.
- Talking to other containers of the stack: put them on `egress` too (they
  then lose their own internet access) or hand over data through volumes.
- Mount source code `:ro`; the agent's writes go to a dedicated volume.
- Need a new domain: open a PR to `config/egress-allowlist.txt` saying who
  needs it and why. The deploy recreates the proxy with the new list.

## What it does not protect

- Data sent to an allowed domain. `oaiusercontent.com` holds uploaded files,
  so an injected command could still upload to OpenAI. Keep the list minimal.
- Reading secrets inside the container: give the worker only what it needs.
- Containers that are not on `egress` only: the contract is opt-in.

## Checked on the server (2026-12-10)

`codex exec --dangerously-bypass-approvals-and-sandbox` (codex-cli 0.174.0)
works through `HTTPS_PROXY` and contacts only `chatgpt.com:443` and
`ab.chatgpt.com:443`. With the tinyproxy image: `chatgpt.com`,
`ab.chatgpt.com`, `api.openai.com` CONNECT 200; `example.com` and `1.1.1.1`
via the proxy 403; direct `1.1.1.1:443` curl exit 7; DNS of `example.com`
curl exit 6.
