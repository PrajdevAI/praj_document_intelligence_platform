"""Value normalization for verified fields (DeployH-44).

The copier (B3) produces the literal text the document shows. This module
turns that literal into a canonical, machine-comparable form per field
``kind`` -- money -> plain decimal string, date -> ISO-8601 -- WITHOUT
inventing anything:

- A value that does not parse cleanly is reported ``ok=False`` with a
  reason; the verifier turns that into a failed check. It is never coerced.
- Ambiguous inputs (``01/02/2026`` with no tenant date-order hint) are
  reported ``ok=False, ambiguous=True`` rather than guessed.
- Money must carry at least one digit before the decimal separator, so a
  truncated literal such as ``.25`` (the DeployH-44 fixture defect: the
  ``$536`` prefix was lost upstream) fails instead of silently becoming
  0.25.

Normalized values are stored ALONGSIDE the literal; grounding is always
checked on the literal.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

_WS = re.compile(r"\s+")


@dataclass(frozen=True)
class Normalized:
    ok: bool
    value: str | None = None
    reason: str = ""
    currency: str | None = None
    ambiguous: bool = False


# ---------- money / number --------------------------------------------------

_CURRENCY_SYMBOLS = {
    "$": "USD", "US$": "USD", "€": "EUR", "£": "GBP", "₹": "INR", "¥": "JPY",
    "RS.": "INR", "RS": "INR", "A$": "AUD", "C$": "CAD", "S$": "SGD",
}
_ISO_CODE = re.compile(r"^[A-Z]{3}$")
_THOUSANDS_SPACE = re.compile(r"(?<=\d)[\s  '’](?=\d{3}\b)")

_US = re.compile(r"^\d{1,3}(,\d{3})+(\.\d+)?$|^\d+(\.\d+)?$")
_EU = re.compile(r"^\d{1,3}(\.\d{3})+(,\d+)?$|^\d+,\d{1,2}$")
_IN = re.compile(r"^\d{1,2}(,\d{2})+,\d{3}(\.\d+)?$")


def _strip_currency(text: str) -> tuple[str, str | None]:
    t = text.strip()
    upper = t.upper()
    # Longest symbols first so "US$" wins over "$".
    for sym in sorted(_CURRENCY_SYMBOLS, key=len, reverse=True):
        if upper.startswith(sym):
            return t[len(sym):].strip(), _CURRENCY_SYMBOLS[sym]
        if upper.endswith(sym):
            return t[: len(t) - len(sym)].strip(), _CURRENCY_SYMBOLS[sym]
    parts = t.split()
    if len(parts) == 2:
        if _ISO_CODE.match(parts[0].upper()):
            return parts[1], parts[0].upper()
        if _ISO_CODE.match(parts[1].upper()):
            return parts[0], parts[1].upper()
    return t, None


def _parse_decimal(body: str) -> Decimal | None:
    body = _THOUSANDS_SPACE.sub("", body)
    if _IN.match(body) or _US.match(body):
        # "1,234" (comma + exactly 3 digits) is a thousands separator.
        return Decimal(body.replace(",", ""))
    if _EU.match(body):
        return Decimal(body.replace(".", "").replace(",", "."))
    return None


def normalize_money(text: str) -> Normalized:
    raw = (text or "").strip()
    if not raw:
        return Normalized(False, reason="empty")
    negative = False
    body = raw
    if body.startswith("(") and body.endswith(")"):
        negative, body = True, body[1:-1].strip()
    if body.startswith(("-", "−")):
        negative, body = True, body[1:].strip()
    elif body.endswith("-"):
        negative, body = True, body[:-1].strip()
    body, currency = _strip_currency(body)
    if body.startswith("-"):
        negative, body = True, body[1:].strip()
    if not body or not body[0].isdigit():
        # Covers ".25", "$.00", "Total: 5" etc. -- the value is incomplete
        # or the cited block contains more than the amount.
        return Normalized(False, reason="not_a_complete_amount", currency=currency)
    try:
        dec = _parse_decimal(body)
    except InvalidOperation:
        dec = None
    if dec is None:
        return Normalized(False, reason="unparseable_amount", currency=currency)
    if negative:
        dec = -dec
    return Normalized(True, value=str(dec), currency=currency)


def normalize_number(text: str) -> Normalized:
    raw = (text or "").strip()
    if not raw:
        return Normalized(False, reason="empty")
    neg = raw.startswith("-")
    body = raw[1:] if neg else raw
    if not body or not body[0].isdigit():
        return Normalized(False, reason="not_a_number")
    try:
        dec = _parse_decimal(body)
    except InvalidOperation:
        dec = None
    if dec is None:
        return Normalized(False, reason="not_a_number")
    return Normalized(True, value=str(-dec if neg else dec))


def to_decimal(normalized_value: str | None) -> Decimal | None:
    if normalized_value is None:
        return None
    try:
        return Decimal(normalized_value)
    except InvalidOperation:
        return None


# ---------- dates -----------------------------------------------------------

_MONTHS = {
    m: i for i, names in enumerate(
        (
            (), ("jan", "january"), ("feb", "february"), ("mar", "march"),
            ("apr", "april"), ("may",), ("jun", "june"), ("jul", "july"),
            ("aug", "august"), ("sep", "sept", "september"), ("oct", "october"),
            ("nov", "november"), ("dec", "december"),
        )
    ) for m in names
}

_ISO = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$")
_NUMERIC = re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2}|\d{4})$")
_DMY_TEXT = re.compile(r"^(\d{1,2})(?:st|nd|rd|th)?[\s\-/.]+([A-Za-z]{3,9})\.?[\s\-/.,]+(\d{2}|\d{4})$")
_MDY_TEXT = re.compile(r"^([A-Za-z]{3,9})\.?[\s\-/.]+(\d{1,2})(?:st|nd|rd|th)?,?[\s\-/.]+(\d{2}|\d{4})$")


def _year(y: str) -> int:
    return int(y) + 2000 if len(y) == 2 else int(y)


def _iso(y: int, m: int, d: int) -> Normalized:
    try:
        return Normalized(True, value=date(y, m, d).isoformat())
    except ValueError:
        return Normalized(False, reason="invalid_calendar_date")


def normalize_date(text: str, *, date_order: str | None = None) -> Normalized:
    """``date_order`` is a tenant hint: ``"DMY"`` or ``"MDY"``; None = unknown."""
    raw = _WS.sub(" ", (text or "").strip())
    if not raw:
        return Normalized(False, reason="empty")
    m = _ISO.match(raw)
    if m:
        return _iso(int(m[1]), int(m[2]), int(m[3]))
    m = _DMY_TEXT.match(raw)
    if m and m[2].lower() in _MONTHS:
        return _iso(_year(m[3]), _MONTHS[m[2].lower()], int(m[1]))
    m = _MDY_TEXT.match(raw)
    if m and m[1].lower() in _MONTHS:
        return _iso(_year(m[3]), _MONTHS[m[1].lower()], int(m[2]))
    m = _NUMERIC.match(raw)
    if m:
        a, b, y = int(m[1]), int(m[2]), _year(m[3])
        if a > 12 and b <= 12:
            return _iso(y, b, a)  # unambiguously D/M
        if b > 12 and a <= 12:
            return _iso(y, a, b)  # unambiguously M/D
        if a == b:
            return _iso(y, a, b)
        if date_order == "DMY":
            return _iso(y, b, a)
        if date_order == "MDY":
            return _iso(y, a, b)
        return Normalized(False, reason="ambiguous_day_month", ambiguous=True)
    return Normalized(False, reason="unparseable_date")


# ---------- dispatch ----------------------------------------------------------


def normalize(kind: str, text: str, *, date_order: str | None = None) -> Normalized:
    """Normalize one literal according to the schema field ``kind``."""
    if kind == "money":
        return normalize_money(text)
    if kind == "date":
        return normalize_date(text, date_order=date_order)
    if kind == "number":
        return normalize_number(text)
    collapsed = _WS.sub(" ", (text or "").strip())
    if not collapsed:
        return Normalized(False, reason="empty")
    return Normalized(True, value=collapsed)
