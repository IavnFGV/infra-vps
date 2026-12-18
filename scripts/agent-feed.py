#!/usr/bin/env python3
"""Host-side feed for the ops-agent (infra-vps#11). Stdlib only, run as root.

The agent sits in a locked container: it cannot see the host's listening
ports, users and SSH keys, the certificates, or GitHub (its egress allows only
the model APIs). This task collects those facts on the host and writes them
as JSON into a folder the agent gets read-only (/host/agent-feed):

  AGENT_FEED_DIR/host.json    listeners, login users, authorized_keys
                              fingerprints, certificate expiry, failed units,
                              disk/memory, reboot-required
  AGENT_FEED_DIR/github.json  workflow runs and closed PRs of the service
                              repos in the last AGENT_FEED_GITHUB_HOURS hours
  AGENT_FEED_DIR/github-runs/<owner>__<repo>-<run id>.txt
                              the failed jobs' log around the first error, one
                              file per failed run in the window (infra-vps#15);
                              the run's "logs" field in github.json names it

The GitHub token (GITHUB_FIX_TOKEN from the notify config, the same as the
security fix bot's) stays on the host: files hold only the facts. Key
comments are dropped (they may hold e-mail addresses), PR titles are cut:
they are written by strangers on public repos (prompt injection), the
agent's instructions say so.

Usage: agent-feed.py [host|github|all]   (default all; scheduled-tasks/agent-feed.sh)
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def _load_github_read():
    # python3 -I does not put the script's directory on sys.path.
    spec = importlib.util.spec_from_file_location("github_read", Path(__file__).resolve().parent / "github_read.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gh = _load_github_read()
REPO_ROOT = Path(__file__).resolve().parents[1]
FEED_DIR = Path(os.environ.get("AGENT_FEED_DIR", "/var/lib/infra-vps/agent-feed"))
GITHUB_API_URL = os.environ.get("GITHUB_API_URL", "https://api.github.com")
GITHUB_HOURS = float(os.environ.get("AGENT_FEED_GITHUB_HOURS", "48"))
DEFAULT_REPOS = gh.DEFAULT_REPOS
REPOS = os.environ.get("AGENT_FEED_REPOS", DEFAULT_REPOS).split()
CERT_DIR = Path(os.environ.get("AGENT_FEED_CERT_DIR", str(REPO_ROOT / "certbot" / "conf" / "live")))
PASSWD = Path(os.environ.get("AGENT_FEED_PASSWD", "/etc/passwd"))
REBOOT_FILE = Path(os.environ.get("AGENT_FEED_REBOOT_FILE", "/var/run/reboot-required"))
DECRYPT_BIN = os.environ.get("DECRYPT_SCRIPT", str(REPO_ROOT / "scripts" / "decrypt-value.sh"))
TITLE_MAX = 120
LOGS_DIR = "github-runs"
LOGS_PER_RUN = int(os.environ.get("AGENT_FEED_LOGS_PER_RUN", "10"))  # new log downloads per feed run
NOLOGIN = ("/usr/sbin/nologin", "/sbin/nologin", "/bin/false", "/usr/bin/false", "/bin/sync")


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sh(cmd: list[str], timeout: float = 20) -> tuple[int, str]:
    if not shutil.which(cmd[0]):
        return 127, f"{cmd[0]}: not found"
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, errors="replace")
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    return res.returncode, res.stdout if res.returncode == 0 else (res.stderr or res.stdout)


def write_json(name: str, data: dict) -> Path:
    FEED_DIR.mkdir(parents=True, exist_ok=True)
    target = FEED_DIR / name
    tmp = FEED_DIR / f".{name}.tmp"
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.chmod(0o644)
    os.replace(tmp, target)
    return target


# ---- host -----------------------------------------------------------------------

_PROC = re.compile(r'\(\("([^"]+)"')


def parse_ss(text: str, proto: str) -> list[dict]:
    """`ss -Hlnp` lines -> [{proto, local, process}] (deduplicated, sorted)."""
    seen = set()
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        local = parts[3]
        match = _PROC.search(line)
        seen.add((proto, local, match.group(1) if match else ""))
    return [{"proto": p, "local": l, "process": c} for p, l, c in sorted(seen)]


def login_users(passwd_text: str) -> list[dict]:
    users = []
    for line in passwd_text.splitlines():
        parts = line.split(":")
        if len(parts) < 7:
            continue
        name, uid, home, shell = parts[0], int(parts[2] or -1), parts[5], parts[6]
        if shell in NOLOGIN or not shell:
            continue
        if uid == 0 or 1000 <= uid < 65534:
            users.append({"name": name, "uid": uid, "home": home, "shell": shell})
    return users


def key_fingerprints(path: Path) -> list[str] | str:
    """`ssh-keygen -lf` -> ["SHA256:... (ED25519)"]; comments dropped (e-mails)."""
    if not path.is_file():
        return []
    code, out = sh(["ssh-keygen", "-lf", str(path)])
    if code != 0:
        return f"error: {out.strip()[:200]}"
    keys = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            keys.append(f"{parts[1]} {parts[-1]}")
    return keys


def cert_expiry() -> list[dict]:
    certs = []
    if not CERT_DIR.is_dir():
        return certs
    for cert in sorted(CERT_DIR.glob("*/cert.pem")):
        code, out = sh(["openssl", "x509", "-noout", "-enddate", "-in", str(cert)])
        item = {"name": cert.parent.name}
        if code == 0 and "=" in out:
            end = dt.datetime.strptime(out.strip().split("=", 1)[1], "%b %d %H:%M:%S %Y %Z")
            end = end.replace(tzinfo=dt.timezone.utc)
            item["not_after"] = end.strftime("%Y-%m-%dT%H:%M:%SZ")
            item["days_left"] = int((end - dt.datetime.now(dt.timezone.utc)).total_seconds() // 86400)
        else:
            item["error"] = out.strip()[:200]
        certs.append(item)
    return certs


def host_facts() -> dict:
    facts: dict = {"generated": now_iso()}
    code, out = sh(["ss", "-Htlnp"])
    facts["tcp_listen"] = parse_ss(out, "tcp") if code == 0 else f"error: {out[:200]}"
    code, out = sh(["ss", "-Hulnp"])
    facts["udp_listen"] = parse_ss(out, "udp") if code == 0 else f"error: {out[:200]}"
    try:
        users = login_users(PASSWD.read_text())
    except OSError as exc:
        users = []
        facts["users_error"] = str(exc)
    for user in users:
        user["authorized_keys"] = key_fingerprints(Path(user["home"]) / ".ssh" / "authorized_keys")
    facts["login_users"] = users
    facts["certificates"] = cert_expiry()
    code, out = sh(["systemctl", "--failed", "--no-legend", "--plain", "--no-pager"])
    facts["failed_units"] = [l.split()[0] for l in out.splitlines() if l.strip()] if code == 0 else out[:200]
    usage = shutil.disk_usage("/")
    facts["disk_root"] = {"total_gb": round(usage.total / 2**30, 1), "used_pct": round(100 * usage.used / usage.total, 1)}
    try:
        mem = dict(l.split(":", 1) for l in Path("/proc/meminfo").read_text().splitlines() if ":" in l)
        total = int(mem["MemTotal"].split()[0]) // 1024
        avail = int(mem["MemAvailable"].split()[0]) // 1024
        facts["memory_mb"] = {"total": total, "available": avail}
    except (OSError, KeyError, ValueError):
        pass
    facts["reboot_required"] = REBOOT_FILE.exists()
    return facts


# ---- GitHub ----------------------------------------------------------------------

def load_token() -> str:
    """GITHUB_FIX_TOKEN from the notify config (same files as notify-telegram.sh)."""
    if os.environ.get("NOTIFY_CONFIG_FILE"):
        files = [Path(os.environ["NOTIFY_CONFIG_FILE"])]
    else:
        files = [REPO_ROOT / "config" / "notify.env", Path("/etc/infra-vps/notify.env")]
    value = ""
    for path in files:
        if not path.is_file():
            continue
        for line in path.read_text().splitlines():
            key, sep, val = line.strip().partition("=")
            if sep and key.strip() == "GITHUB_FIX_TOKEN":
                value = val.strip().strip("'\"")
    if value.startswith("enc:"):
        env = {**os.environ, "INFRA_MASTER_KEY_FILE": os.environ.get(
            "INFRA_MASTER_KEY_FILE", "/opt/infra-secrets/master.key")}
        value = subprocess.run([DECRYPT_BIN, value], check=True, text=True,
                               capture_output=True, env=env).stdout.strip()
    return value


def github_get(path: str, token: str):
    req = urllib.request.Request(f"{GITHUB_API_URL}{path}", headers={
        "Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "infra-vps-agent-feed"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def cut(text: str | None, limit: int = TITLE_MAX) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def repo_events(repo: str, token: str, since: dt.datetime) -> dict:
    stamp = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    out: dict = {"repo": repo, "runs": [], "prs": []}
    try:
        runs = github_get(f"/repos/{repo}/actions/runs?per_page=50&created=%3E%3D{urllib.parse.quote(stamp)}", token)
        for run in runs.get("workflow_runs", []):
            out["runs"].append({
                "workflow": cut(run.get("name"), 60), "event": run.get("event"),
                "branch": cut(run.get("head_branch"), 60), "status": run.get("status"),
                "conclusion": run.get("conclusion"), "created": run.get("created_at"),
                "actor": (run.get("actor") or {}).get("login"), "run": run.get("run_number"),
                "id": run.get("id"), "sha": (run.get("head_sha") or "")[:12],
                "title": cut(run.get("display_title")),
            })
    except (urllib.error.URLError, OSError, ValueError) as exc:
        out["runs_error"] = cut(str(exc), 200)
    try:
        prs = github_get(f"/repos/{repo}/pulls?state=closed&sort=updated&direction=desc&per_page=50", token)
        for pr in prs:
            closed = pr.get("closed_at") or ""
            if closed < stamp:
                continue
            out["prs"].append({
                "number": pr.get("number"), "title": cut(pr.get("title")),
                "author": (pr.get("user") or {}).get("login"), "merged": bool(pr.get("merged_at")),
                "closed": closed,
            })
        opened = github_get(f"/repos/{repo}/pulls?state=open&per_page=50", token)
        out["open_prs"] = [{"number": p.get("number"), "title": cut(p.get("title")),
                            "author": (p.get("user") or {}).get("login"), "created": p.get("created_at")}
                           for p in opened]
    except (urllib.error.URLError, OSError, ValueError) as exc:
        out["prs_error"] = cut(str(exc), 200)
    return out


def summarize(repos: list[dict]) -> dict:
    merged = [p for r in repos for p in r.get("prs", []) if p["merged"]]
    failed = [{"repo": r["repo"], **run} for r in repos for run in r.get("runs", [])
              if run.get("conclusion") in ("failure", "timed_out", "startup_failure")]
    return {"merged_prs": len(merged),
            "merged_by_dependabot": sum(1 for p in merged if (p.get("author") or "").startswith("dependabot")),
            "failed_runs": len(failed),
            "failed": [f"{f['repo']} {f['workflow']} #{f['run']} ({f['created']})" for f in failed][:20]}


def github_feed() -> dict:
    data: dict = {"generated": now_iso(), "hours": GITHUB_HOURS}
    try:
        token = load_token()
    except (subprocess.CalledProcessError, OSError) as exc:
        token = ""
        data["error"] = f"cannot decrypt GITHUB_FIX_TOKEN: {cut(str(exc), 200)}"
    if not token:
        data.setdefault("error", "no GITHUB_FIX_TOKEN in the notify config")
        return data
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=GITHUB_HOURS)
    repos = [repo_events(repo, token, since) for repo in REPOS]
    data["summary"] = summarize(repos)
    data["repos"] = repos
    failed_run_logs(repos, token)
    return data


def failed_run_logs(repos: list[dict], token: str) -> None:
    """One text file per failed run in the window (logs never change once the
    run is over, so a file is fetched once); files of runs that left the
    window are removed. Sets run["logs"] to the file name."""
    folder = FEED_DIR / LOGS_DIR
    folder.mkdir(mode=0o755, parents=True, exist_ok=True)
    keep, fetched = set(), 0
    for repo in repos:
        for run in repo.get("runs", []):
            if run.get("conclusion") not in gh.FAILED or not isinstance(run.get("id"), int):
                continue
            name = f"{repo['repo'].replace('/', '__')}-{run['id']}.txt"
            keep.add(name)
            path = folder / name
            if not path.exists():
                if fetched >= LOGS_PER_RUN:
                    continue  # next feed run
                fetched += 1
                try:
                    text = gh.run_logs(repo["repo"], run["id"], token)
                except (gh.GitHubError, ValueError, KeyError) as exc:
                    text = f"log unavailable: {cut(str(exc), 300)}"
                tmp = folder / f".{name}.tmp"
                tmp.write_text(text + "\n", encoding="utf-8")
                tmp.chmod(0o644)
                os.replace(tmp, path)
            run["logs"] = f"{LOGS_DIR}/{name}"
    for old in folder.glob("*.txt"):
        if old.name not in keep:
            old.unlink(missing_ok=True)


def main(argv: list[str]) -> int:
    what = argv[0] if argv else "all"
    if what not in ("host", "github", "all"):
        print(__doc__, file=sys.stderr)
        return 2
    if what in ("host", "all"):
        print(f"wrote {write_json('host.json', host_facts())}")
    if what in ("github", "all"):
        feed = github_feed()
        print(f"wrote {write_json('github.json', feed)}" + (f" ({feed['error']})" if feed.get("error") else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
