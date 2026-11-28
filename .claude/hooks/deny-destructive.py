#!/usr/bin/env python
"""PreToolUse hook: block AWS, production-DB, remote-git, and destructive
local operations for the Praj Document Intelligence autonomous workflow.

The Claude Code harness pipes a JSON tool-call object to stdin. For Bash and
PowerShell tool calls we scrape the command string and compare it against a
set of regex patterns. A match returns exit code 2 with a reason on stderr,
which causes the harness to deny the call. Anything else is allowed.

The script is intentionally dependency-free so it runs under the system
Python without the project virtualenv.
"""
from __future__ import annotations

import json
import re
import sys
from typing import Iterable

PROD_DB_HOST = "prajai-postgres-prod.caloi2e0svah.us-east-1.rds.amazonaws.com"

DENY_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\baws\b", "AWS CLI is denied in the autonomous workflow."),
    (r"\bgcloud\b", "gcloud CLI is denied in the autonomous workflow."),
    (r"\bazure\b|\baz\s+(login|account|group|deployment|vm|storage)\b",
     "Azure CLI is denied in the autonomous workflow."),
    (r"\bterraform\b|\bcdk\b|\bpulumi\b|\bsam\s+(deploy|sync|build)\b",
     "IaC deploy tools are denied in the autonomous workflow."),
    (r"\bsls\b|\bserverless\s+(deploy|remove)\b",
     "Serverless deploy is denied."),
    (r"\bgit\s+push\b", "git push to any remote is denied."),
    (r"\bgit\s+remote\s+(add|set-url)\b",
     "Modifying git remotes is denied."),
    (r"\bgit\s+(reset\s+--hard|clean\s+-fd?)\b",
     "Destructive git commands are denied."),
    (re.escape(PROD_DB_HOST),
     f"Access to the production database host {PROD_DB_HOST} is denied."),
    (r"\bPGPASSWORD\b", "Inline PGPASSWORD usage is denied."),
    (r"\brm\s+-rf\b", "rm -rf is denied."),
    (r"Remove-Item\s+[^|]*-Recurse[^|]*-Force",
     "Remove-Item -Recurse -Force is denied."),
    (r"\bmkfs\b|\bdd\s+if=", "Disk-destructive commands are denied."),
    (r":\s*\(\s*\)\s*\{\s*:\|\s*:&\s*\}\s*;\s*:",
     "Fork-bomb pattern is denied."),
    (r"\bcurl\b[^|]*\|\s*(sh|bash|zsh|python)\b",
     "curl|shell execution is denied."),
    (r"\bwget\b[^|]*\|\s*(sh|bash|zsh|python)\b",
     "wget|shell execution is denied."),
    (r"\bshutdown\b|\breboot\b|\bhalt\b",
     "System shutdown commands are denied."),
    (r"\bdocker\s+(push|login)\b",
     "docker push / login is denied."),
    (r"\bgh\s+(pr\s+(create|merge)|release\s+create|repo\s+create)\b",
     "GitHub write operations via gh are denied."),
    (r"\bnpm\s+publish\b|\bpip\s+upload\b|\btwine\s+upload\b",
     "Package publishing is denied."),
)

COMPILED: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(p, re.IGNORECASE), msg) for p, msg in DENY_PATTERNS
)


def scrape_command(payload: dict) -> str | None:
    tool = payload.get("tool_name") or payload.get("tool") or ""
    if tool not in ("Bash", "PowerShell"):
        return None
    tool_input = payload.get("tool_input") or payload.get("input") or {}
    return tool_input.get("command")


def deny_reason(command: str) -> str | None:
    for pattern, msg in COMPILED:
        if pattern.search(command):
            return msg
    return None


def main(argv: Iterable[str]) -> int:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0

    command = scrape_command(payload)
    if not command:
        return 0

    reason = deny_reason(command)
    if reason is None:
        return 0

    sys.stderr.write(
        "[praj-autonomous-deny] "
        f"{reason}\n"
        "Skipping this operation and continuing with independent tasks.\n"
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
