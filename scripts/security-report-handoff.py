#!/usr/bin/env python3
"""Hand the daily security report to the ops-agent instead of Telegram (infra-vps#11).

Used by scheduled-tasks/security-report.sh only when SECURITY_REPORT_TO_AGENT=on
(default off: the report goes to Telegram with buttons, exactly as before).
Writes AGENT_FEED_DIR/security-report.json, read-only for the agent:

  {"id": "<date>-<hash of the message>", "created": "...",
   "report": "/host/var/log/infra-vps-security/latest.txt",
   "message": "<the text that would have gone to Telegram>",
   "fixes": [{"id", "label", "action", "fixes", "total", "restarts", "blocked",
              "command": ["infra-vps-security-fix", "run", "<id>"] | null}]}

A fix's command is what the agent may put into request_root: the root executor
(docs/agent-requests.md) asks the author with a button, like the old report
did. `infra-vps-security-fix` is a link to security-fix-bot.py installed by
009-setup-security-fix-bot.sh. A blocked fix (e.g. no GITHUB_FIX_TOKEN) has none.

Exit code != 0 = not handed over; the caller then sends to Telegram as before.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sys
from pathlib import Path

FIX_COMMAND = "infra-vps-security-fix"
MESSAGE_MAX = 12000


def build(message: str, fixes: dict, now: dt.datetime) -> dict:
    digest = hashlib.sha256(message.encode("utf-8")).hexdigest()[:10]
    items = []
    for proposal in (fixes.get("proposals") or {}).values():
        if proposal.get("status") not in (None, "pending"):
            continue
        blocked = proposal.get("blocked") or ""
        items.append({
            "id": proposal.get("id"), "label": proposal.get("label"),
            "action": (proposal.get("action") or {}).get("type"),
            "fixes": proposal.get("fixes"), "total": proposal.get("total"),
            "restarts": proposal.get("restarts") or [], "blocked": blocked,
            "command": None if blocked else [FIX_COMMAND, "run", str(proposal.get("id"))],
        })
    return {"id": f"{now:%Y%m%dT%H%M}-{digest}", "created": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "report": "/host/var/log/infra-vps-security/latest.txt",
            "fixes_expire": fixes.get("expires"),
            "message": message[:MESSAGE_MAX], "fixes": items}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--message", required=True, type=Path)
    parser.add_argument("--fixes", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    if not args.out.parent.is_dir():
        print(f"[handoff] {args.out.parent} missing (009-setup-security-fix-bot.sh creates it)", file=sys.stderr)
        return 1
    message = args.message.read_text(encoding="utf-8")
    try:
        fixes = json.loads(args.fixes.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        fixes = {}
    data = build(message, fixes, dt.datetime.now(dt.timezone.utc))
    tmp = args.out.with_name(f".{args.out.name}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.chmod(0o644)
    os.replace(tmp, args.out)
    print(f"[handoff] {args.out}: {data['id']}, {len(data['fixes'])} fix proposal(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
