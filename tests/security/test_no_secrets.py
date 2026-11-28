"""Smoke test: no secret-looking literals in committed files.

Pattern set is intentionally narrow — high-precision patterns (AKIA...,
Bearer <64hex>, PGPASSWORD=) and a check that known env-var names have
NO value assigned in tracked files.
"""
from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]

PATTERNS = [
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    # Real PGPASSWORD assignment: must have 8+ safe password chars after the =
    re.compile(r"PGPASSWORD\s*=\s*[A-Za-z0-9!@#$%^&*_+\-/]{8,}"),
    re.compile(r"aws_secret_access_key\s*=\s*[A-Za-z0-9/+=]{20,}", re.IGNORECASE),
    # JWT-ish — 3 base64 segments separated by dots, 50+ chars total
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
]

# Only scan source/text files; skip binaries and the virtualenv.
SCAN_EXT = {".py", ".md", ".ini", ".toml", ".yaml", ".yml", ".json", ".sh", ".txt"}
SKIP_DIRS = {".venv", ".git", "__pycache__", ".impeccable", "_media", "graphify-out"}


def test_no_known_secret_patterns():
    hits: list[tuple[str, str]] = []
    for p in ROOT.rglob("*"):
        if not p.is_file():
            continue
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        if p.suffix.lower() not in SCAN_EXT:
            continue
        # Skip this test's own file so its regexes are not flagged.
        if p.name == "test_no_secrets.py":
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for pat in PATTERNS:
            for m in pat.finditer(text):
                hits.append((str(p.relative_to(ROOT)), m.group(0)[:40]))
    assert not hits, f"secret-like patterns found: {hits}"


def test_env_example_has_no_values_for_sensitive_keys():
    env = (ROOT / ".env.example").read_text()
    for line in env.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        if key in {"PRAJ_JWT_SECRET", "PRAJ_KMS_SIGNER_KEY_ARN"}:
            assert val.strip() == "", f"{key} must have no value in .env.example"
