"""Root executor of the server agent's requests (infra-vps#8). Stdlib only.

Loaded by security-fix-bot.py (same process, same Telegram bot, same admin
check); does nothing unless AGENT_REQUESTS=on in the notify config.

Who can write what (docs/agent-requests.md):
  INBOX    /var/lib/infra-vps/agent-requests/inbox   1 MiB tmpfs owned by uid
           10001 (ops-agent), mounted read-write into the agent: requests only
  RESULTS  /var/lib/infra-vps/agent-requests/results root:10001 0750, mounted
           read-only: one <id>.json per request, written here
  STATE    /var/lib/infra-vps/agent-executor/state.json  root 0600, never
           mounted: pending approvals (nonce, argv, message id), counters
  RULES    /etc/infra-vps/agent-allow.json  root 0600, never mounted

The executor reads nothing but the inbox, the rules and its own state (never
logs, so log contents cannot steer it). A request is argv, executed without a
shell, with a clean environment. Approval = a Telegram button pressed by an
admin; the button carries a one-time random nonce of a pending entry whose
argv was copied out of the inbox on arrival, so the agent cannot change it
after it was shown, and the shown command must still be in the message.

Request file  INBOX/<id>.json  (write <anything not ending in .json>, then rename):
  {"id": "<id>", "argv": ["systemctl", "restart", "nginx"],
   "reason": "why, one or two sentences", "service": "nginx"}
  id = [A-Za-z0-9][A-Za-z0-9_-]{0,63}, equal to the file name; service optional.

Result file   RESULTS/<id>.json:
  {"id", "status": pending|done|failed|rejected|expired|invalid,
   "decision": rule|once|always|reject|timeout|..., "argv", "exit_code",
   "output" (last 4000 chars), "error", "received", "finished"}

GitHub requests (infra-vps#15) use the same inbox and result files, but run
no command and never ask: reads of the service repos (file, diff, failed-job
log) and an issue in a private repo (AGENT_GITHUB_ISSUE_REPOS), with the
host's GITHUB_FIX_TOKEN, rate-limited. Code: github_read.py.
  {"id": "<id>", "reason": "why", "github": {"op": "file", "repo": "o/r",
   "path": "tests/x.py", "ref": "main", "first": 1, "last": 200}}
  op diff: base, head; op log: run (the run id from github.json);
  op issue: title, body (Markdown). AGENT_GITHUB=off turns them all off.

Rule file: {"rules": [{"argv": [...], "added": ..., "by": ..., "request": ...}]}
  A rule matches when it has exactly as many elements as the request and
  every element matches: a literal equals the argument byte for byte, or the
  whole element is one placeholder: {name} {int} {ip} {pkg} (see PLACEHOLDERS).
  No prefixes, no wildcards for "the rest", no partial placeholders.
  "Always allow" stores the request's exact argv (no placeholders).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import importlib.util
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import time
from pathlib import Path

REQUESTS_DIR = Path(os.environ.get("AGENT_REQUESTS_DIR", "/var/lib/infra-vps/agent-requests"))
INBOX = REQUESTS_DIR / "inbox"
RESULTS = REQUESTS_DIR / "results"
STATE_FILE = Path(os.environ.get("AGENT_STATE_DIR", "/var/lib/infra-vps/agent-executor")) / "state.json"
RULES_FILE = Path(os.environ.get("AGENT_RULES_FILE", "/etc/infra-vps/agent-allow.json"))
AGENT_UID = int(os.environ.get("AGENT_UID", "10001"))
AGENT_GID = int(os.environ.get("AGENT_GID", str(AGENT_UID)))
EXEC_PATH = os.environ.get("AGENT_EXEC_PATH",
                           "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")

MAX_FILE_BYTES = 8192
MAX_FILES_PER_SCAN = 20
MAX_ARGS = 32
MAX_ARG_LEN = 512
MAX_COMMAND_LEN = 2000
OUTPUT_KEEP = 4000
KEEP_SECONDS = 7 * 24 * 3600          # results and seen ids
STRAY_SECONDS = 600                   # unfinished/foreign inbox files
FINAL = ("done", "failed", "rejected", "expired", "invalid")

FILE_NAME = re.compile(r"([A-Za-z0-9][A-Za-z0-9_-]{0,63})\.json")
COMMAND_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")
SERVICE = re.compile(r"[A-Za-z0-9._-]{0,64}")
PRINTABLE_ASCII = re.compile(r"[\x20-\x7e]+")


def _load_github_read():
    spec = importlib.util.spec_from_file_location("github_read", Path(__file__).resolve().parent / "github_read.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gh = _load_github_read()
GITHUB_OUTPUT_KEEP = 60_000
GITHUB_OPS = {"file": ({"repo", "path"}, {"ref", "first", "last"}),
              "diff": ({"repo", "base", "head"}, set()),
              "log": ({"repo", "run"}, set()),
              "issue": ({"repo", "title", "body"}, set())}


def _ip(value: str) -> bool:
    try:
        return str(ipaddress.ip_address(value)) == value
    except ValueError:
        return False


# A placeholder is a whole argument, never a part of one; none of them can
# start with "-" (no option injection) or contain "/" or a space.
PLACEHOLDERS = {
    "{name}": lambda v: re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", v) is not None,
    "{int}": lambda v: re.fullmatch(r"[0-9]{1,9}", v) is not None,
    "{ip}": _ip,
    "{pkg}": lambda v: re.fullmatch(r"[a-z0-9][a-z0-9+.-]*(:[a-z0-9]+)?", v) is not None,
}

# Commands whose effect depends on something other than their arguments
# (a script, another command they start): never "always", only "once".
NO_ALWAYS = re.compile(
    r"(sh|bash|dash|zsh|ksh|fish|busybox|env|sudo|su|doas|runuser|setpriv|nsenter|chroot|"
    r"unshare|xargs|nohup|timeout|nice|ionice|stdbuf|setsid|script|watch|flock|systemd-run|"
    r"python[0-9.]*|perl[0-9.]*|ruby[0-9.]*|node|php[0-9.]*|lua[0-9.]*|awk|gawk|mawk|find|make)")


def log(text: str) -> None:  # replaced by the bot's log() (fixes.log)
    print(text, flush=True)


def send(tg, method: str, **params) -> dict:
    """A Telegram call that never raises: a lost message must not lose a request."""
    try:
        return tg.call(method, **params) or {}
    except Exception as exc:  # noqa: BLE001
        log(f"agent-request: Telegram {method} failed: {type(exc).__name__}: {exc}")
        return {}


def now() -> float:
    return time.time()


def iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---- config ------------------------------------------------------------------

def enabled(config: dict) -> bool:
    return config.get("AGENT_REQUESTS", "off").strip().lower() in ("on", "true", "yes", "1")


def setting(config: dict, key: str, default: int) -> int:
    try:
        return max(0, int(config.get(key, default)))
    except ValueError:
        return default


# ---- requests ----------------------------------------------------------------

def display(argv: list[str]) -> str:
    return shlex.join(argv)


def digest(argv: list[str]) -> str:
    return hashlib.sha256(json.dumps(argv).encode()).hexdigest()


def clean_text(value: str, limit: int) -> str:
    """Agent-written free text for Telegram: one line, printable, short."""
    text = "".join(c if c.isprintable() else " " for c in value)
    return " ".join(text.split())[:limit]


def validate_argv(argv) -> str | None:
    if not isinstance(argv, list) or not 1 <= len(argv) <= MAX_ARGS:
        return f"argv must be a list of 1..{MAX_ARGS} strings"
    for arg in argv:
        if not isinstance(arg, str) or not 1 <= len(arg) <= MAX_ARG_LEN:
            return f"every argument must be a string of 1..{MAX_ARG_LEN} characters"
        if not PRINTABLE_ASCII.fullmatch(arg):
            return "arguments must be printable ASCII (no control, Unicode or invisible characters)"
        if "agent-requests" in arg:
            return "arguments must not refer to the request folders (the agent writes there)"
    if len(display(argv)) > MAX_COMMAND_LEN:
        return f"command longer than {MAX_COMMAND_LEN} characters"
    if not COMMAND_NAME.fullmatch(argv[0]):
        return "argv[0] must be a bare command name (no path), looked up in the executor's PATH"
    if not resolve(argv[0]):
        return f"command not found: {argv[0]}"
    return None


def resolve(name: str) -> str | None:
    return shutil.which(name, path=EXEC_PATH)


def clean_body(value: str, limit: int) -> str:
    """Multi-line agent text (issue body): printable characters and newlines."""
    return "".join(c if c.isprintable() or c == "\n" else " " for c in value)[:limit]


def validate_github(spec) -> tuple[dict | None, str | None]:
    """Shape only; the repo is checked against the config when it runs."""
    if not isinstance(spec, dict) or spec.get("op") not in GITHUB_OPS:
        return None, f"github.op must be one of: {', '.join(GITHUB_OPS)}"
    required, optional = GITHUB_OPS[spec["op"]]
    fields = set(spec) - {"op"}
    if required - fields or fields - required - optional:
        return None, f"github {spec['op']} takes {sorted(required)} and optional {sorted(optional)}"
    out = {"op": spec["op"]}
    try:
        if not isinstance(spec["repo"], str) or not gh.REPO.fullmatch(spec["repo"]):
            raise ValueError("repo must be owner/name")
        out["repo"] = spec["repo"]
        if spec["op"] == "file":
            out["path"] = gh.check_path(spec["path"])
            out["ref"] = gh.check_ref(spec.get("ref", "main"))
            for key in ("first", "last"):
                if key in spec:
                    if not isinstance(spec[key], int) or isinstance(spec[key], bool) or not 1 <= spec[key] <= 1_000_000:
                        raise ValueError(f"{key} must be a line number")
                    out[key] = spec[key]
        elif spec["op"] == "diff":
            out["base"] = gh.check_ref(spec["base"], "base")
            out["head"] = gh.check_ref(spec["head"], "head")
        elif spec["op"] == "log":
            if not isinstance(spec["run"], int) or isinstance(spec["run"], bool) or spec["run"] <= 0:
                raise ValueError("run must be the run id (a number) from github.json")
            out["run"] = spec["run"]
        else:
            if not isinstance(spec["title"], str) or not clean_text(spec["title"], gh.ISSUE_TITLE_MAX):
                raise ValueError("title is required")
            if not isinstance(spec["body"], str) or not spec["body"].strip():
                raise ValueError("body is required")
            out["title"] = clean_text(spec["title"], gh.ISSUE_TITLE_MAX)
            out["body"] = clean_body(spec["body"], gh.ISSUE_BODY_MAX)
    except ValueError as exc:
        return None, f"github {spec['op']}: {exc}"
    return out, None


def validate_request(data, file_id: str) -> tuple[dict | None, str | None]:
    if not isinstance(data, dict):
        return None, "request must be a JSON object"
    if "github" in data:
        unknown = set(data) - {"id", "github", "reason"}
        if unknown:
            return None, f"unknown fields: {sorted(unknown)}"
        if data.get("id") != file_id:
            return None, "id must equal the file name without .json"
        reason = data.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            return None, "reason is required"
        spec, error = validate_github(data["github"])
        if error:
            return None, error
        return {"id": file_id, "github": spec, "reason": clean_text(reason, 500)}, None
    unknown = set(data) - {"id", "argv", "reason", "service"}
    if unknown:
        return None, f"unknown fields: {sorted(unknown)}"
    if data.get("id") != file_id:
        return None, "id must equal the file name without .json"
    error = validate_argv(data.get("argv"))
    if error:
        return None, error
    reason, service = data.get("reason"), data.get("service", "")
    if not isinstance(reason, str) or not reason.strip():
        return None, "reason is required"
    if not isinstance(service, str) or not SERVICE.fullmatch(service):
        return None, "service must be [A-Za-z0-9._-]{0,64}"
    return {"id": file_id, "argv": list(data["argv"]), "reason": clean_text(reason, 500),
            "service": service}, None


def always_allowed(argv: list[str]) -> bool:
    """May this exact argv become a rule? Not for interpreters/wrappers, and
    not when an argument looks like a placeholder (it would be read as one)."""
    return not NO_ALWAYS.fullmatch(argv[0]) and not any("{" in a or "}" in a for a in argv)


# ---- rules -------------------------------------------------------------------

def validate_rule(rule) -> str | None:
    argv = rule.get("argv") if isinstance(rule, dict) else None
    if not isinstance(argv, list) or not 1 <= len(argv) <= MAX_ARGS:
        return "argv must be a list"
    for element in argv:
        if not isinstance(element, str) or not element or not PRINTABLE_ASCII.fullmatch(element):
            return "elements must be non-empty printable ASCII strings"
        if ("{" in element or "}" in element) and element not in PLACEHOLDERS:
            return f"bad placeholder {element!r} (allowed whole elements: {', '.join(PLACEHOLDERS)})"
    if argv[0] in PLACEHOLDERS or not COMMAND_NAME.fullmatch(argv[0]):
        return "argv[0] must be a literal command name"
    if NO_ALWAYS.fullmatch(argv[0]):
        return f"{argv[0]} cannot be allowed by a rule (interpreter/wrapper)"
    return None


def load_rules() -> tuple[list[dict], str | None]:
    """Valid rules and an error if the file is unreadable (then: no rules)."""
    try:
        data = json.loads(RULES_FILE.read_text())
    except FileNotFoundError:
        return [], None
    except (OSError, json.JSONDecodeError) as exc:
        return [], f"{RULES_FILE}: {exc}"
    rules = data.get("rules") if isinstance(data, dict) else None
    if not isinstance(rules, list):
        return [], f"{RULES_FILE}: no \"rules\" list"
    good = []
    for n, rule in enumerate(rules):
        error = validate_rule(rule)
        if error:
            log(f"agent-rules: rule {n} ignored: {error}")
        else:
            good.append(rule)
    return good, None


def rule_matches(rule: list[str], argv: list[str]) -> bool:
    if len(rule) != len(argv):
        return False
    for element, arg in zip(rule, argv):
        check = PLACEHOLDERS.get(element)
        if check is None:
            if element != arg:
                return False
        elif not check(arg):
            return False
    return True


def matching_rule(argv: list[str]) -> list[str] | None:
    rules, error = load_rules()
    if error:
        log(f"agent-rules: {error}; no rule applies")
    for rule in rules:
        if rule_matches(rule["argv"], argv):
            return rule["argv"]
    return None


def add_rule(argv: list[str], by: str, request_id: str) -> str | None:
    if not always_allowed(argv):
        return "this command cannot become a rule"
    try:
        data = json.loads(RULES_FILE.read_text())
    except FileNotFoundError:
        data = {"rules": []}
    except (OSError, json.JSONDecodeError) as exc:
        return f"rules file unreadable, not overwritten: {exc}"
    if not isinstance(data, dict) or not isinstance(data.get("rules"), list):
        return "rules file has no \"rules\" list, not overwritten"
    if not any(isinstance(r, dict) and r.get("argv") == argv for r in data["rules"]):
        data["rules"].append({"argv": argv, "added": iso(now()), "by": by, "request": request_id})
    write_private(RULES_FILE, json.dumps(data, indent=1) + "\n")
    return None


def write_private(path: Path, text: str, mode: int = 0o600, gid: int = -1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.chmod(tmp, mode)
    if gid >= 0:
        os.chown(tmp, -1, gid)
    os.replace(tmp, path)


# ---- state and results -------------------------------------------------------

def load_state() -> dict:
    try:
        state = json.loads(STATE_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        state = {}
    state.setdefault("pending", {})
    state.setdefault("auto_runs", [])
    state.setdefault("seen", {})
    return state


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_private(STATE_FILE, json.dumps(state, indent=1))


def write_result(request_id: str, **fields) -> None:
    result = {"id": request_id, **fields}
    write_private(RESULTS / f"{request_id}.json", json.dumps(result, indent=1), 0o640, AGENT_GID)


def read_inbox_file(path: Path) -> bytes:
    """Only a regular file of the agent's uid, not linked elsewhere, small."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("not a regular file")
        if st.st_uid != AGENT_UID:
            raise ValueError(f"owner uid {st.st_uid}, expected {AGENT_UID}")
        if st.st_nlink != 1:
            raise ValueError("file has other hard links")
        if st.st_size > MAX_FILE_BYTES:
            raise ValueError(f"larger than {MAX_FILE_BYTES} bytes")
        return os.read(fd, MAX_FILE_BYTES + 1)
    finally:
        os.close(fd)


def take_requests() -> list[tuple[str, dict | None, str | None]]:
    """Read and remove request files: [(id, request or None, error)]."""
    taken = []
    try:
        entries = sorted(os.scandir(INBOX), key=lambda e: e.name)
    except OSError as exc:
        log(f"agent-request: inbox {INBOX} unreadable: {exc}")
        return []
    for entry in entries:
        match = FILE_NAME.fullmatch(entry.name)
        try:
            if not match:
                if entry.is_file(follow_symlinks=False) or entry.is_symlink():
                    if now() - entry.stat(follow_symlinks=False).st_mtime > STRAY_SECONDS:
                        os.unlink(entry.path)
                continue
            if len(taken) >= MAX_FILES_PER_SCAN:
                break
            try:
                raw = read_inbox_file(Path(entry.path))
                request, error = validate_request(json.loads(raw), match.group(1))
            except (ValueError, OSError) as exc:  # JSONDecodeError is a ValueError
                request, error = None, f"unreadable request: {exc}"
            os.unlink(entry.path)
            taken.append((match.group(1), request, error))
        except OSError as exc:
            log(f"agent-request: {entry.name}: {exc}")
    return taken


# ---- execution ---------------------------------------------------------------

def run(argv: list[str], config: dict) -> tuple[bool, int | None, str]:
    timeout = setting(config, "AGENT_CMD_TIMEOUT", 900) or 900
    path = resolve(argv[0])
    if not path:
        return False, None, f"command not found: {argv[0]}"
    env = {"PATH": EXEC_PATH, "LANG": "C.UTF-8", "HOME": "/root"}
    log(f"agent-request $ {display(argv)}")
    try:
        result = subprocess.run([path, *argv[1:]], cwd="/", env=env, text=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=timeout, errors="replace")
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode(errors="replace")
        return False, None, f"{out}\ntimeout after {timeout}s"
    except OSError as exc:
        return False, None, str(exc)
    return result.returncode == 0, result.returncode, result.stdout


def short(output: str, ok: bool) -> str:
    lines = [line for line in output.splitlines() if line.strip()]
    keep = lines[-(3 if ok else 10):]
    return ("…\n" if len(keep) < len(lines) else "") + "\n".join(keep)[-1200:]


def finish(request: dict, decision: str, ok: bool, code, output: str, by: str = "") -> None:
    status = "done" if ok else "failed"
    log(f"agent-request {request['id']} {status} exit={code} decision={decision}"
        f"{' by user ' + by if by else ''}\n{output[-20000:]}")
    write_result(request["id"], status=status, decision=decision, argv=request["argv"],
                 exit_code=code, output=output[-OUTPUT_KEEP:], received=request.get("received"),
                 finished=iso(now()))


# ---- the loop: called by the bot before every getUpdates ----------------------

def tick(tg, config: dict, chat: str) -> None:
    state = load_state()
    changed = expire(tg, state, chat)
    taken = take_requests()
    for request_id, request, error in taken:
        changed = True
        try:
            handle_request(tg, config, chat, state, request_id, request, error)
        except Exception as exc:  # noqa: BLE001 - the file is gone, answer the agent
            log(f"agent-request {request_id} executor error: {type(exc).__name__}: {exc}")
            write_result(request_id, status="failed", decision="executor-error",
                         error=f"{type(exc).__name__}: {exc}", finished=iso(now()))
    cutoff = now() - KEEP_SECONDS
    if state.get("cleaned", 0) < now() - 3600:
        state["cleaned"] = now()
        state["seen"] = {k: v for k, v in state["seen"].items() if v > cutoff}
        for path in RESULTS.glob("*.json"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                pass
        changed = True
    if changed:
        save_state(state)


def handle_request(tg, config, chat, state, request_id, request, error) -> None:
    received = iso(now())
    if request_id in state["seen"] or any(p["id"] == request_id for p in state["pending"].values()):
        log(f"agent-request {request_id} refused: duplicate id")
        return  # never overwrite the result of the first request with this id
    state["seen"][request_id] = now()
    if error:
        log(f"agent-request {request_id} invalid: {error}")
        write_result(request_id, status="invalid", decision="invalid", error=error,
                     received=received, finished=received)
        return
    request["received"] = received
    if "github" in request:
        handle_github(tg, config, chat, state, request)
        return
    argv = request["argv"]
    log(f"agent-request {request_id} received: argv={json.dumps(argv)} service={request['service']!r} "
        f"reason={json.dumps(request['reason'], ensure_ascii=False)}")

    rule = matching_rule(argv)
    limit = setting(config, "AGENT_AUTO_PER_HOUR", 10)
    state["auto_runs"] = [t for t in state["auto_runs"] if t > now() - 3600]
    note = ""
    if rule is not None and len(state["auto_runs"]) < limit:
        state["auto_runs"].append(now())
        save_state(state)  # count it even if the command crashes the bot
        log(f"agent-request {request_id} allowed by rule {json.dumps(rule)}")
        ok, code, output = run(argv, config)
        finish(request, "rule", ok, code, output)
        send(tg, "sendMessage", chat_id=chat, disable_web_page_preview=True,
                text=f"🤖 Агент, по правилу: {display(argv)} — "
                     + ("✅ сделано" if ok else f"❌ код {code}\n{short(output, ok)}"))
        return
    if rule is not None:
        note = f"\n⚠️ Есть правило, но лимит автодействий ({limit} в час) исчерпан."

    max_pending = setting(config, "AGENT_MAX_PENDING", 5)
    if len(state["pending"]) >= max_pending:
        log(f"agent-request {request_id} rejected: {max_pending} requests already wait for an answer")
        write_result(request_id, status="rejected", decision="too-many-pending", argv=argv,
                     error=f"{max_pending} requests already wait for an answer",
                     received=received, finished=received)
        return

    ttl = setting(config, "AGENT_REQUEST_TTL", 1800)
    nonce = secrets.token_hex(8)
    shown = display(argv)
    text = (f"🤖 Агент просит выполнить от root:\n\n{shown}\n\n"
            + (f"Сервис: {request['service']}\n" if request["service"] else "")
            + f"Зачем (со слов агента): {request['reason']}\n"
            f"Заявка {request_id}, без ответа отказ через {max(1, ttl // 60)} мин.{note}")
    buttons = [{"text": "✅ Один раз", "callback_data": f"areq:once:{nonce}"}]
    if always_allowed(argv):
        buttons.append({"text": "♾ Всегда", "callback_data": f"areq:always:{nonce}"})
    buttons.append({"text": "✖ Отклонить", "callback_data": f"areq:reject:{nonce}"})
    sent = send(tg, "sendMessage", chat_id=chat, text=text, disable_web_page_preview=True,
                   reply_markup={"inline_keyboard": [buttons]})
    message_id = ((sent or {}).get("result") or {}).get("message_id")
    if message_id is None:
        log(f"agent-request {request_id}: Telegram did not take the message; it will expire")
    state["pending"][nonce] = {**request, "digest": digest(argv), "shown": shown,
                               "message_id": message_id, "expires": now() + ttl, "text": text}
    write_result(request_id, status="pending", decision="waiting", argv=argv, received=received,
                 expires=iso(now() + ttl))
    log(f"agent-request {request_id} waits for an answer (nonce {nonce[:4]}…)")


def github_enabled(config: dict) -> bool:
    return config.get("AGENT_GITHUB", "on").strip().lower() not in ("off", "false", "no", "0")


def handle_github(tg, config: dict, chat: str, state: dict, request: dict) -> None:
    """Reads and the issue: no command, no button; limits, allowed repos."""
    spec, request_id, received = request["github"], request["id"], request["received"]
    shown = {k: v for k, v in spec.items() if k != "body"}
    log(f"agent-request {request_id} github {json.dumps(shown, ensure_ascii=False)} "
        f"reason={json.dumps(request['reason'], ensure_ascii=False)}")

    def refuse(status: str, decision: str, error: str) -> None:
        log(f"agent-request {request_id} github {status}: {error}")
        write_result(request_id, status=status, decision=decision, github=shown, error=error,
                     received=received, finished=iso(now()))

    if not github_enabled(config):
        return refuse("rejected", "github-off", "GitHub requests are off (AGENT_GITHUB=off)")
    issue = spec["op"] == "issue"
    allowed = (gh.repos(config, "AGENT_GITHUB_ISSUE_REPOS", gh.DEFAULT_ISSUE_REPOS) if issue
               else gh.repos(config))
    if spec["repo"] not in allowed:
        return refuse("invalid", "invalid", f"repo must be one of: {' '.join(allowed)}")
    token = config.get("GITHUB_FIX_TOKEN", "")
    if not token:
        return refuse("failed", "no-token", "GITHUB_FIX_TOKEN is not configured")
    key, window, limit = (("github_issues", 86400, setting(config, "AGENT_GITHUB_ISSUES_PER_DAY", 3)) if issue
                          else ("github_reads", 3600, setting(config, "AGENT_GITHUB_PER_HOUR", 30)))
    stamps = [t for t in state.get(key, []) if t > now() - window]
    if len(stamps) >= limit:
        state[key] = stamps
        return refuse("rejected", "rate-limit",
                      f"at most {limit} {'issues a day' if issue else 'GitHub reads an hour'}")
    state[key] = stamps + [now()]
    save_state(state)
    try:
        if spec["op"] == "file":
            output = gh.read_file(spec["repo"], spec["path"], spec["ref"], token, spec.get("first"), spec.get("last"))
        elif spec["op"] == "diff":
            output = gh.diff(spec["repo"], spec["base"], spec["head"], token)
        elif spec["op"] == "log":
            output = gh.run_logs(spec["repo"], spec["run"], token)
        else:
            output = gh.create_issue(spec["repo"], spec["title"], spec["body"], token)
    except (gh.GitHubError, ValueError, KeyError) as exc:
        return refuse("failed", "github", str(exc)[:1000])
    log(f"agent-request {request_id} github done: {len(output)} chars")
    write_result(request_id, status="done", decision="github", github=shown,
                 output=output[:GITHUB_OUTPUT_KEEP], received=received, finished=iso(now()))
    if issue:
        send(tg, "sendMessage", chat_id=chat, disable_web_page_preview=True,
             text=f"🤖 Агент завёл issue: {output}\n{spec['title']}")


def expire(tg, state: dict, chat: str) -> bool:
    changed = False
    for nonce, entry in list(state["pending"].items()):
        if entry["expires"] > now():
            continue
        del state["pending"][nonce]
        changed = True
        log(f"agent-request {entry['id']} expired without an answer")
        write_result(entry["id"], status="expired", decision="timeout", argv=entry["argv"],
                     received=entry.get("received"), finished=iso(now()))
        if entry.get("message_id") is not None:
            send(tg, "editMessageText", chat_id=chat, message_id=entry["message_id"],
                    text=f"⌛ Истекло без ответа — отказано.\n\n{entry['shown']}")
    return changed


def handle_callback(tg, config: dict, callback: dict, answer, chat: str, user: str) -> None:
    """data = areq:<once|always|reject>:<nonce>; the admin check is done by the bot."""
    message = callback.get("message") or {}
    parts = (callback.get("data") or "").split(":")
    action, nonce = (parts[1], parts[2]) if len(parts) == 3 else ("", "")
    if not enabled(config):
        answer("Заявки агента выключены")
        return
    state = load_state()
    entry = state["pending"].get(nonce)
    if entry is None or action not in ("once", "always", "reject"):
        answer("Заявка уже обработана или устарела")
        return
    if entry["expires"] <= now():
        answer("Заявка устарела")
        expire(tg, state, chat)
        save_state(state)
        return
    # The button belongs to the message that showed exactly this command.
    if (entry.get("message_id") is None or message.get("message_id") != entry["message_id"]
            or entry["shown"] not in (message.get("text") or "")
            or digest(entry["argv"]) != entry["digest"] or display(entry["argv"]) != entry["shown"]):
        log(f"agent-request {entry['id']}: button does not match the shown request; refused")
        answer("Кнопка не совпадает с заявкой")
        return
    # One answer per request: remove it before doing anything (no replays).
    del state["pending"][nonce]
    save_state(state)
    request = {k: entry[k] for k in ("id", "argv", "reason", "service", "received")}
    message_id = entry["message_id"]

    if action == "reject":
        answer("Отклонено")
        log(f"agent-request {entry['id']} rejected by user {user}")
        write_result(entry["id"], status="rejected", decision="reject", argv=entry["argv"],
                     received=entry.get("received"), finished=iso(now()))
        send(tg, "editMessageText", chat_id=chat, message_id=message_id,
                text=f"✖ Отклонено.\n\n{entry['text']}")
        return

    note = ""
    if action == "always":
        error = add_rule(entry["argv"], user, entry["id"])
        if error:
            log(f"agent-request {entry['id']}: rule not saved: {error}")
            note = f"\n⚠️ Правило не сохранено: {error}"
        else:
            log(f"agent-request {entry['id']}: rule added by user {user}: {json.dumps(entry['argv'])}")
            note = "\n♾ Добавлено правило: такая же команда дальше без вопроса."
    answer("Запущено")
    log(f"agent-request {entry['id']} approved ({action}) by user {user}")
    send(tg, "editMessageText", chat_id=chat, message_id=message_id,
            text=f"⏳ Выполняется ({'один раз' if action == 'once' else 'всегда'}).{note}\n\n{entry['text']}")
    ok, code, output = run(entry["argv"], config)
    finish(request, action, ok, code, output, by=user)
    header = "✅ Готово" if ok else f"❌ Не удалось (код {code})"
    send(tg, "editMessageText", chat_id=chat, message_id=message_id,
            text=f"{header}.{note}\n\n{entry['text']}")
    send(tg, "sendMessage", chat_id=chat, disable_web_page_preview=True,
            text=f"{header}: {entry['shown']}\n{short(output, ok)}")


# ---- shell helper: security-fix-bot.py agent-check <file> ---------------------

def check_file(path: str) -> int:
    """Validate a request file and say what would happen; runs nothing."""
    name = os.path.basename(path)
    match = FILE_NAME.fullmatch(name)
    if not match:
        print(f"bad file name {name!r}: must be <id>.json, id = {FILE_NAME.pattern}")
        return 1
    try:
        request, error = validate_request(json.loads(Path(path).read_text()), match.group(1))
    except (OSError, ValueError) as exc:
        request, error = None, str(exc)
    if error:
        print(f"invalid: {error}")
        return 1
    if "github" in request:
        print(f"github request: {json.dumps({k: v for k, v in request['github'].items() if k != 'body'})}")
        print("would run without asking (read-only, or an issue in AGENT_GITHUB_ISSUE_REPOS), rate-limited")
        return 0
    rule = matching_rule(request["argv"])
    print(f"command: {display(request['argv'])}")
    if rule is not None:
        print(f"would run without asking (rule {json.dumps(rule)})")
    else:
        print("would ask in Telegram: once"
              + (" / always" if always_allowed(request["argv"]) else "") + " / reject")
    return 0
