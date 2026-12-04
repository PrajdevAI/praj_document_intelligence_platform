"""Extraction — pointer-only (B1/B3) + copier (B2 locality guard elsewhere).

The extractor returns ``{field: Pointer}`` where Pointer carries
``block_ids`` and a ``join`` rule. The copier then applies the join rule to
produce the literal value; the model never writes the value itself.

DSPy + Instructor are referenced by signature, not imported hard — tests
use a ``StubExtractor`` that returns a canned pointer dict. The prod
``BedrockExtractor`` lives behind the same ``Extractor`` Protocol.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from ..errors import ValidationFailed
from .parsing import Block

JOIN_RULES = ("concat_none", "concat_whitespace", "sum", "pick_first")


@dataclass(frozen=True)
class Pointer:
    """B1 contract — one evidence record per field."""

    block_ids: tuple[str, ...]
    join: str | None  # one of JOIN_RULES, or None for single-block fields

    def __post_init__(self) -> None:
        if not self.block_ids:
            raise ValueError("Pointer.block_ids may not be empty")
        if self.join is not None and self.join not in JOIN_RULES:
            raise ValueError(f"unknown join rule {self.join!r}")
        if len(self.block_ids) == 1 and self.join is not None:
            # Spec: single-block fields use join=None.
            raise ValueError("single-block Pointer must have join=None")


@dataclass
class ExtractionResult:
    pointers: dict[str, Pointer]
    values: dict[str, str | float]
    # Tokens/cost — surfaced so CostLedger can attribute them.
    input_tokens: int = 0
    output_tokens: int = 0
    cost_cents: int = 0
    # DeployH-44 — filled by ``schema_mapping.finalize``; all defaulted so
    # pre-DeployH-44 checkpoints and callers rehydrate unchanged.
    # field -> canonical normalized value (None when it would not parse).
    normalized: dict[str, str | None] = field(default_factory=dict)
    # field -> "required" | "optional" | "additional" | "line_item"
    field_classes: dict[str, str] = field(default_factory=dict)
    # returned name -> canonical name, for every rename the mapper applied.
    mapping: dict[str, str] = field(default_factory=dict)
    # KindSchema.schema_id the result was finalized against ("" = legacy).
    schema_id: str = ""


class Extractor(Protocol):
    def extract(self, blocks: Sequence[Block], *, kind: str) -> ExtractionResult:
        ...


# ---------- B3: deterministic copier -------------------------------------


_AMOUNT_CLEAN = re.compile(r"[^\d.,-]")


def copy_value(pointer: Pointer, blocks_by_id: Mapping[str, Block]) -> str:
    """Apply the join rule to produce the literal value."""
    try:
        texts = [blocks_by_id[bid]["text"] for bid in pointer.block_ids]
    except KeyError as exc:
        raise ValidationFailed(f"evidence references unknown block id: {exc}") from exc

    if pointer.join is None:
        return texts[0].strip()
    if pointer.join == "concat_whitespace":
        joined = " ".join(t.strip() for t in texts)
        return re.sub(r"\s+", " ", joined).strip()
    if pointer.join == "concat_none":
        joined = "".join(t.strip() for t in texts)
        # Collapse double punctuation (",,"), preserve at most one "."
        joined = re.sub(r",,+", ",", joined)
        return joined
    if pointer.join == "sum":
        from .normalize import normalize_money  # local: avoid import cycle

        total = 0.0
        for t in texts:
            # DeployH-44: parse through the money normalizer first so
            # accounting negatives "(1,234.00)" and EU "1.234,56" sum
            # correctly; fall back to the legacy cleaner otherwise.
            parsed = normalize_money(t)
            if parsed.ok and parsed.value is not None:
                total += float(parsed.value)
                continue
            cleaned = _AMOUNT_CLEAN.sub("", t).replace(",", "")
            if cleaned in ("", "-", "."):
                continue
            total += float(cleaned)
        return f"{total:.2f}"
    if pointer.join == "pick_first":
        return texts[0].strip()
    raise ValidationFailed(f"unknown join rule: {pointer.join}")


# ---------- Stub extractor (tests, dev) ----------------------------------


@dataclass
class StubExtractor:
    """Deterministic extractor used by tests.

    Takes a pre-built ``{field: Pointer}`` map and attaches it to whatever
    blocks it is given. Values are computed by the copier, not invented.
    """

    pointers: dict[str, Pointer] = field(default_factory=dict)
    input_tokens: int = 0
    output_tokens: int = 0
    cost_cents: int = 0

    def extract(self, blocks: Sequence[Block], *, kind: str) -> ExtractionResult:
        blocks_by_id = {b["id"]: b for b in blocks}
        values: dict[str, str | float] = {}
        for fname, ptr in self.pointers.items():
            values[fname] = copy_value(ptr, blocks_by_id)
        return ExtractionResult(
            pointers=dict(self.pointers),
            values=values,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cost_cents=self.cost_cents,
        )
