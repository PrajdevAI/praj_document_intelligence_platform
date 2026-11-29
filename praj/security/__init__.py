"""H1 — PII masking (default-on for pii_structural kinds).

A single module. The masker runs on raw-layer text *before* persist and
*before* any model call. Dev uses regex detectors; prod swaps in Amazon
Comprehend via the ``detect`` adapter interface without changing callers.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

# Order matters: more specific patterns first so a credit-card doesn't
# get swallowed by the generic account-number rule.
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("EMAIL", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    # US SSN
    ("SSN", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    # Credit/Debit, 13-19 digit groups separated by space/dash/none
    ("CREDIT_DEBIT_NUMBER", re.compile(r"\b(?:\d[ -]?){13,19}\b")),
    ("PHONE", re.compile(r"\b(?:\+?\d{1,3}[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b")),
    # IBAN-ish: 2 letters, 2 digits, 11-30 alphanumerics
    ("BANK_ACCOUNT_NUMBER", re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")),
)


@dataclass(frozen=True)
class PiiSpan:
    start: int
    end: int
    label: str


def detect(text: str) -> list[PiiSpan]:
    """Return non-overlapping PII spans, first-match-wins."""
    spans: list[PiiSpan] = []
    occupied: list[tuple[int, int]] = []
    for label, pat in _PATTERNS:
        for m in pat.finditer(text):
            s, e = m.start(), m.end()
            if any(not (e <= os_ or s >= oe) for os_, oe in occupied):
                continue  # overlaps an earlier (higher-priority) span
            spans.append(PiiSpan(s, e, label))
            occupied.append((s, e))
    spans.sort(key=lambda sp: sp.start)
    return spans


def mask(text: str, spans: Sequence[PiiSpan] | None = None) -> str:
    """Return ``text`` with every PII span replaced by ``[<LABEL>]``.

    The replacement is length-preserving where possible is not required —
    evidence block IDs are preserved; downstream code reads masked text.
    """
    if spans is None:
        spans = detect(text)
    if not spans:
        return text
    out: list[str] = []
    cursor = 0
    for sp in spans:
        out.append(text[cursor:sp.start])
        out.append(f"[{sp.label}]")
        cursor = sp.end
    out.append(text[cursor:])
    return "".join(out)


def mask_blocks(
    blocks: Iterable[dict],
    *,
    detector: Callable[[str], list[PiiSpan]] = detect,
) -> list[dict]:
    """Mask the ``text`` field in each raw-layer block, in place-safe copy.

    The block shape is ``{id, page, bbox, text, kind}`` — we keep every
    other field so the evidence contract (B1) still holds.
    """
    out = []
    for b in blocks:
        copy = dict(b)
        text = copy.get("text") or ""
        copy["text"] = mask(text, detector(text))
        out.append(copy)
    return out
