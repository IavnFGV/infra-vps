"""GitHub for the server agent, host side (infra-vps#15). Stdlib only.

Used by agent-feed.py (logs of failed jobs into the feed) and by
agent_executor.py (requests "github": file, diff, log, issue). The token
stays on the host; the agent gets text only.

Every call is a fixed API path built here from validated parts: a repo from
the allowed list, a ref/path/sha made of safe characters. Nothing the agent
writes becomes a URL by itself.
"""

from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

GITHUB_API_URL = os.environ.get("GITHUB_API_URL", "https://api.github.com")
DEFAULT_REPOS = ("IavnFGV/infra-vps IavnFGV/ops-agent IavnFGV/EnglishBot-with-agents "
                 "IavnFGV/report-hub IavnFGV/tts-service IavnFGV/busy-chat")
DEFAULT_ISSUE_REPOS = "IavnFGV/ops-agent"   # private: an issue there leaks nothing
FAILED = ("failure", "timed_out", "startup_failure")

REPO = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
PATH = re.compile(r"[A-Za-z0-9_.@+-][A-Za-z0-9_.@+/-]{0,299}")
TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ", re.M)
PASSED = re.compile(r"\.\.\. (ok|skipped.*)$")   # unittest -v lines of passing tests

FILE_MAX_BYTES = 400_000      # larger files: ask for a line range
LOG_BEFORE = 150               # lines before the first error kept per job
LOG_AFTER = 3                  # after the error comes the job's cleanup
LOG_JOB_CHARS = 16_000
DIFF_MAX_CHARS = 60_000
ISSUE_TITLE_MAX = 120
ISSUE_BODY_MAX = 6000


class GitHubError(Exception):
    pass


def repos(config: dict | None = None, key: str = "AGENT_FEED_REPOS", default: str = DEFAULT_REPOS) -> list[str]:
    value = (config or {}).get(key) or os.environ.get(key) or default
    return value.split()


# ---- transport ---------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def request(method: str, path: str, token: str, body: dict | None = None,
            accept: str = "application/vnd.github+json", raw: bool = False):
    """One API call. A redirect (job logs) is followed WITHOUT the token: the
    blob storage it points to refuses a foreign Authorization header, and it
    must not get our token anyway."""
    req = urllib.request.Request(
        f"{GITHUB_API_URL}{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Accept": accept,
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "infra-vps-agent",
                 **({"Content-Type": "application/json"} if body is not None else {})})
    try:
        with _opener.open(req, timeout=30) as resp:
            data = resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code in (301, 302, 303, 307, 308) and exc.headers.get("Location"):
            location = exc.headers["Location"]
            if not location.startswith(("https://", "http://127.0.0.1")):
                raise GitHubError(f"refused redirect to {location[:80]}") from None
            plain = urllib.request.Request(location, headers={"User-Agent": "infra-vps-agent"})
            with urllib.request.urlopen(plain, timeout=60) as resp:
                data = resp.read()
        else:
            detail = exc.read(300).decode("utf-8", "replace")
            needed = exc.headers.get("X-Accepted-GitHub-Permissions") or ""
            raise GitHubError(f"HTTP {exc.code} {path.split('?')[0]}"
                              + (f" (token needs {needed})" if needed else "")
                              + (f": {detail}" if detail else "")) from None
    except (urllib.error.URLError, OSError) as exc:
        raise GitHubError(f"{path.split('?')[0]}: {exc}") from None
    if raw:
        return data.decode("utf-8", "replace")
    return json.loads(data) if data else {}


# ---- validation --------------------------------------------------------------

def check_repo(repo, allowed: list[str]) -> str:
    if not isinstance(repo, str) or not REPO.fullmatch(repo) or repo not in allowed:
        raise ValueError(f"repo must be one of: {' '.join(allowed)}")
    return repo


def check_ref(ref, what: str = "ref") -> str:
    if not isinstance(ref, str) or not REF.fullmatch(ref) or ".." in ref or ref.endswith(("/", ".lock")):
        raise ValueError(f"{what} must be a branch, tag or sha ([A-Za-z0-9._/-], no '..')")
    return ref


def check_path(path) -> str:
    if (not isinstance(path, str) or not PATH.fullmatch(path)
            or any(part in ("", ".", "..") for part in path.split("/"))):
        raise ValueError("path must be relative, [A-Za-z0-9_.@+/-], no '.'/'..' parts")
    return path


def q(value: str) -> str:
    return urllib.parse.quote(value, safe="/")


# ---- reads -------------------------------------------------------------------

def read_file(repo: str, path: str, ref: str, token: str,
              first: int | None = None, last: int | None = None) -> str:
    data = request("GET", f"/repos/{repo}/contents/{q(path)}?ref={q(ref)}", token)
    if isinstance(data, list):
        names = [f"{e.get('name')}{'/' if e.get('type') == 'dir' else ''}" for e in data]
        return f"{repo}:{path}@{ref} is a directory:\n" + "\n".join(names)
    if data.get("type") != "file":
        raise GitHubError(f"{path} is a {data.get('type')}, not a file")
    if data.get("encoding") == "base64" and data.get("content"):
        text = base64.b64decode(data["content"]).decode("utf-8", "replace")
    else:  # over 1 MB the contents API sends no content
        text = request("GET", f"/repos/{repo}/contents/{q(path)}?ref={q(ref)}", token,
                       accept="application/vnd.github.raw+json", raw=True)
    if len(text) > FILE_MAX_BYTES:
        text = text[:FILE_MAX_BYTES]
    lines = text.splitlines()
    start = max(1, first or 1)
    end = min(len(lines), last or len(lines))
    body = "\n".join(f"{n:5} {lines[n - 1]}" for n in range(start, end + 1))
    return f"{repo}:{path}@{ref} lines {start}-{end} of {len(lines)}\n{body}"


def diff(repo: str, base: str, head: str, token: str) -> str:
    text = request("GET", f"/repos/{repo}/compare/{q(base)}...{q(head)}", token,
                   accept="application/vnd.github.diff", raw=True)
    head_note = f"{repo} {base}...{head}: {len(text)} chars of diff"
    if len(text) > DIFF_MAX_CHARS:
        text = text[:DIFF_MAX_CHARS] + f"\n… cut at {DIFF_MAX_CHARS} chars; read single files instead"
    return f"{head_note}\n{text}"


def excerpt(log_text: str) -> str:
    """The part of a job log that explains the failure: up to LOG_BEFORE lines
    before the first ##[error] and a few after (not the post-job cleanup),
    timestamps dropped."""
    lines = [line for line in TIMESTAMP.sub("", log_text).splitlines() if not PASSED.search(line)]
    errors = [n for n, line in enumerate(lines) if "##[error]" in line]
    if errors:
        first = errors[0]
        part = lines[max(0, first - LOG_BEFORE):first + LOG_AFTER]
        cut = first - LOG_BEFORE > 0
    else:
        part, cut = lines[-LOG_BEFORE:], len(lines) > LOG_BEFORE
    text = ("…\n" if cut else "") + "\n".join(part)
    if len(text) > LOG_JOB_CHARS:
        text = "…" + text[-LOG_JOB_CHARS:]
    return text


def run_logs(repo: str, run_id: int, token: str) -> str:
    """Excerpts of the failed jobs of one workflow run."""
    run = request("GET", f"/repos/{repo}/actions/runs/{run_id}", token)
    jobs = request("GET", f"/repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=50",
                   token).get("jobs", [])
    head = (f"{repo} run {run_id}: {run.get('name')} #{run.get('run_number')} "
            f"{run.get('event')} {run.get('head_branch')}@{(run.get('head_sha') or '')[:12]} "
            f"-> {run.get('conclusion') or run.get('status')}")
    failed = [j for j in jobs if j.get("conclusion") in FAILED]
    if not failed:
        states = ", ".join(f"{j.get('name')}: {j.get('conclusion') or j.get('status')}" for j in jobs)
        return f"{head}\nno failed jobs ({states or 'no jobs'})"
    parts = [head]
    for job in failed[:3]:
        steps = [s.get("name") for s in job.get("steps", []) if s.get("conclusion") in FAILED]
        try:
            text = excerpt(request("GET", f"/repos/{repo}/actions/jobs/{job['id']}/logs", token, raw=True))
        except GitHubError as exc:
            text = f"(log unavailable: {exc})"
        parts.append(f"=== job {job.get('name')} failed at step: {', '.join(steps) or '?'} ===\n{text}")
    return "\n\n".join(parts)


# ---- the only write: an issue in a private repo -------------------------------

def create_issue(repo: str, title: str, body: str, token: str) -> str:
    footer = ("\n\n---\n_Создано ops-agent автоматически (infra-vps#15). Текст написан моделью, "
              "которая читает логи с чужим текстом: проверяй, прежде чем применять._")
    data = request("POST", f"/repos/{repo}/issues", token,
                   {"title": f"[ops-agent] {title}", "body": body + footer})
    return data.get("html_url") or f"{repo}#{data.get('number')}"
